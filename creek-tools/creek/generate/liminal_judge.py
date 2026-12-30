"""The model's half of the decisions, paradox and synchronicity reports (#2160).

It also judges whether a writing-desk draft keeps a surfaced paradox's
tension (#2250), which a contrast-word list and a word-overlap test stood in
for until then, whether a draft glosses each bespoke ontology term it uses
for a newcomer (#2162), which a ninety-character punctuation window stood in
for until then, and whether a close cross-source pair is a meaningful
coincidence, the synchronicity report's question (#2238), which nothing but a
cosine threshold answered after its regex filter was deleted.

Whether a passage records a decision being made, and whether two passages
take contradictory stances, are judgments, so only a model makes them (epic
#2155: "I'd rather fail than pass on keywords and rules"). The decision title
keywords, the frequency/confidence pattern, the fixed 0.6/0.7/0.9 confidences
and the four paradox rules (opposite phase, opposite confidence on a shared
thread, medicine-versus-toxic dosage, a title contradiction keyword) are
deleted; this module is what replaced them.

Routes and privacy
------------------

:class:`LiminalJudge` holds the routes a pass may use
(:func:`creek.link.cluster_names.stage_routes` for :data:`LIMINAL_JUDGE_STAGE`).
Every passage's **own** tier is asked of
:func:`~creek.classify.llm.router.refuses_off_device`, through
:meth:`~creek.link.cluster_names.NamingRoute.admits`, before a prompt is
built: a passage goes to the first route that admits it, a pair to the first
route that admits both, so an INTIMATE body only ever reaches an
intimate-eligible route. A passage or pair no route admits is not asked
about and is counted in :attr:`LiminalJudge.unseen`. A preservation prompt
carries a draft, not a passage: its tension states the tiers the draft and
the paradox stand on, and a route must admit every one of them
(:meth:`~creek.link.cluster_names.NamingRoute.admits_tier`). A glossing
prompt carries a draft too, and the tiers its cited text stands on.

Refusal
-------

No route, or no route that may see any candidate, raises
:class:`LiminalJudgmentRefusedError` with ``unavailable=True``. A failed call,
or an answer that is not the JSON asked for or leaves a candidate out, raises
it with ``unavailable=False``. Nothing is guessed in either case.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from itertools import chain
from typing import TYPE_CHECKING, Final, TypeVar

from creek.classify.llm.providers import PROVIDER_CALL_FAILURES
from creek.classify.structured import complete_json, object_schema, text_schema
from creek.link.cluster_names import NamingRoute, stage_routes

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Sequence

    from creek.classify.llm.base import LLMProvider
    from creek.classify.llm.completion import Completion
    from creek.classify.structured import JSONSchema
    from creek.config import CreekConfig
    from creek.generate.ontology_glossary import OntologyTerm
    from creek.models import Fragment, PrivacyTier

logger = logging.getLogger(__name__)


LIMINAL_JUDGE_STAGE: Final[str] = "classification"
"""The routing stage these judgments are asked of: a reading of vault content."""

LIMINAL_MODEL_UNAVAILABLE_REASON: Final[str] = "no model available to judge the report"
"""Why a decisions or paradox report refused: no route could see a candidate."""

LIMINAL_JUDGMENT_FAILED_REASON: Final[str] = "the report's judgment failed"
"""Why a decisions or paradox report refused: a model call failed or was unusable."""

DECISION_BATCH: Final[int] = 10
"""Passages one decision prompt carries."""

PAIR_BATCH: Final[int] = 3
"""Pairs one contradiction or coincidence prompt carries.

With six, ``llama3.2:3b`` lost its place and missed two of three real
contradictions. With three it found them all, in no more time (#2456).
"""

MAX_EXCERPT_CHARS: Final[int] = 1500
"""Characters of one passage a prompt carries."""

MAX_REASON_CHARS: Final[int] = 300
"""Longest reason or tension description kept."""

ANSWER_MAX_TOKENS: Final[int] = 1024
"""Completion ceiling for one judgment call of a few candidates."""

VERDICT_MAX_TOKENS: Final[int] = 160
"""Completion ceiling for one verdict, when a call carries many."""

DECISION_PROMPT: Final[str] = (
    "You read notes from one person's private journal. For each note, say in "
    "a few words what it is about, and then what kind of note it is:\n"
    '- "deciding": the writer is in the middle of a real decision of their '
    "own, weighing options, choosing between paths or asking whether to act.\n"
    '- "decided": the choice is made, or it is someone else\'s.\n'
    '- "other": anything else. Most notes are.\n'
    "For each note that is deciding, give one neutral sentence naming what is "
    "being decided and every option the note mentions. Describe; never advise, "
    "rank the options or urge a choice.\n"
    "Answer with JSON only, one verdict for every note, with your own words "
    'and choice in place of each <...>: {{"verdicts": [{{"note": 1, "about": '
    '"<a few words>", "kind": "<deciding, decided or other>", "reason": '
    '"<one sentence, or empty>"}}]}}\n\n'
    "{notes}"
)
"""The decision prompt.

Asked only for what is being decided, ``mistral`` wrote "considering options about
getting a dog" of a note that names three. Asked for the options, it names them (#2561).
"""

CONTRADICTION_PROMPT: Final[str] = (
    "You read pairs of passages written by the same person. For each pair, "
    "say in a few words what each passage holds, and then how the two relate:\n"
    '- "opposed": contradictory stances on the same matter, where one holds '
    "what the other denies or reverses.\n"
    '- "agree": the same stance.\n'
    '- "changed": the same thing at another time, such as the weather, a plant '
    "or how the writer felt.\n"
    '- "unrelated": anything else, including passages that merely share a '
    "topic. Most pairs are.\n"
    "For each pair that is opposed, give one neutral sentence naming the "
    "tension. Never resolve it, judge either side or advise.\n"
    "Answer with JSON only, one verdict for every pair, with your own words "
    'and choice in place of each <...>: {{"verdicts": [{{"pair": 1, "a_holds": '
    '"<a few words>", "b_holds": "<a few words>", "relation": "<opposed, '
    'agree, changed or unrelated>", "tension": "<one sentence, or empty>"}}]}}'
    "\n\n{pairs}"
)
"""The contradiction prompt."""

COINCIDENCE_PROMPT: Final[str] = (
    "You read pairs of passages written by the same person on different "
    "platforms, a month or more apart. For each pair, say in a few words what "
    "each passage means, and then how the two relate:\n"
    '- "same meaning": the two arrive at the same meaning independently, a '
    "meaningful coincidence.\n"
    '- "same thing": a recurring routine, one running project or the same '
    "status posted in two places.\n"
    '- "unrelated": anything else, including passages that merely share a '
    "topic.\n"
    "For each pair with the same meaning, give one neutral sentence naming the "
    "meaning they share. Never interpret it for the writer or advise.\n"
    "Answer with JSON only, one verdict for every pair, with your own words "
    'and choice in place of each <...>: {{"verdicts": [{{"pair": 1, "a_means": '
    '"<a few words>", "b_means": "<a few words>", "relation": "<same meaning, '
    'same thing or unrelated>", "meaning": "<one sentence, or empty>"}}]}}'
    "\n\n{pairs}"
)
"""The synchronicity prompt (#2238)."""


@dataclass(frozen=True)
class _Verdict:
    """What one candidate's entry in an answer holds, in the order it is written.

    A small model asked for a yes or a no says yes: ``llama3.2:3b`` called
    seven of nine ordinary pairs a contradiction. Asked first what it read and
    then which of several kinds that is, it has somewhere to put a no (#2456).

    Attributes:
        number: The field that numbers the candidate.
        answer: The field that holds the judgment.
        reason: The field that holds the reason for a yes.
        said_first: Fields the model fills with what it read.
        kinds: The answers there are, the yes first; empty for true or false.
    """

    number: str
    answer: str
    reason: str
    said_first: tuple[str, ...] = ()
    kinds: tuple[str, ...] = ()

    def schema(self, number: int) -> JSONSchema:
        """Return the shape of candidate *number*'s entry."""
        text = text_schema(MAX_REASON_CHARS)
        judgment: JSONSchema = (
            {"type": "string", "enum": list(self.kinds)}
            if self.kinds
            else {"type": "boolean"}
        )
        return object_schema(
            {
                self.number: {"const": number},
                **dict.fromkeys(self.said_first, text),
                self.answer: judgment,
                self.reason: text,
            }
        )

    def is_yes(self, said: object) -> bool:
        """Report whether *said* is the yes, or refuse an answer that isn't one."""
        if self.kinds:
            if said in self.kinds:
                return said == self.kinds[0]
        elif isinstance(said, bool):
            return said
        raise LiminalJudgmentRefusedError(unavailable=False)


_DECISION: Final[_Verdict] = _Verdict(
    number="note",
    said_first=("about",),
    answer="kind",
    kinds=("deciding", "decided", "other"),
    reason="reason",
)
_CONTRADICTION: Final[_Verdict] = _Verdict(
    number="pair",
    said_first=("a_holds", "b_holds"),
    answer="relation",
    kinds=("opposed", "agree", "changed", "unrelated"),
    reason="tension",
)
_COINCIDENCE: Final[_Verdict] = _Verdict(
    number="pair",
    said_first=("a_means", "b_means"),
    answer="relation",
    kinds=("same meaning", "same thing", "unrelated"),
    reason="meaning",
)

TENSION_BATCH: Final[int] = 12
"""Tensions one preservation prompt carries; the desk surfaces at most twelve."""

MAX_DRAFT_CHARS: Final[int] = 20000
"""Characters of a draft a preservation prompt carries: a whole desk draft."""

PRESERVATION_PROMPT: Final[str] = (
    "You read a draft and some tensions its writer's own notes hold. For each "
    "tension, say whether the draft flattens it: takes up the matter but "
    "states only one side, or settles it as if the other side were not "
    "there. A draft that keeps both sides visible has not flattened it, and "
    "neither has a draft that does not take the matter up at all.\n"
    "For each tension the draft flattens, give one neutral sentence naming "
    "the side it left out. Never rewrite the draft or advise.\n"
    'Answer with JSON only: {{"verdicts": [{{"tension": 1, "flattened": <true or '
    'false>, "reason": "<one sentence, or empty>"}}]}}, one verdict for '
    "every tension.\n\n"
    "Draft:\n{draft}\n\n{tensions}"
)
"""The paradox-preservation prompt (#2250)."""

GLOSS_TERM_BATCH: Final[int] = 30
"""Terms one glossing prompt carries: the whole registry in one call."""

GLOSS_PROMPT: Final[str] = (
    "You read a draft written for a newcomer and some terms from its "
    "writer's own vocabulary, each with what it means. For each term, say "
    "whether the draft uses it unglossed: the term appears, and where it "
    "first appears the draft does not explain it in words a newcomer could "
    "follow. A term the draft does not use is not unglossed, and neither is "
    "an ordinary English word that only shares a term's spelling.\n"
    "For each unglossed term, give one neutral sentence naming what a "
    "newcomer is left without. Never rewrite the draft or advise.\n"
    'Answer with JSON only: {{"verdicts": [{{"term": 1, "unglossed": <true or '
    'false>, "reason": "<one sentence, or empty>"}}]}}, one verdict for every term.\n\n'
    "Draft:\n{draft}\n\n{terms}"
)
"""The jargon-glossing prompt (#2162)."""


@dataclass(frozen=True)
class _DraftQuestion:
    """How one draft-reading judgment is asked and answered.

    Attributes:
        prompt: The prompt template, with ``{draft}`` and a listing slot.
        slot: The listing slot's name in *prompt*.
        header: The word numbering each listed item (``"Tension"``).
        flag: The verdict's boolean field.
        batch: How many items one prompt carries.
    """

    prompt: str
    slot: str
    header: str
    flag: str
    batch: int


_PRESERVATION_QUESTION: Final[_DraftQuestion] = _DraftQuestion(
    prompt=PRESERVATION_PROMPT,
    slot="tensions",
    header="Tension",
    flag="flattened",
    batch=TENSION_BATCH,
)
"""The paradox-preservation question (#2250)."""

_GLOSS_QUESTION: Final[_DraftQuestion] = _DraftQuestion(
    prompt=GLOSS_PROMPT,
    slot="terms",
    header="Term",
    flag="unglossed",
    batch=GLOSS_TERM_BATCH,
)
"""The jargon-glossing question (#2162)."""

_JSON_OBJECT_RE: Final[re.Pattern[str]] = re.compile(r"\{.*\}", re.DOTALL)
"""The outermost JSON object in an answer wrapped in prose or fences."""


class LiminalJudgmentRefusedError(RuntimeError):
    """The model judgment a report needs was not made.

    Attributes:
        unavailable: ``True`` when no route may see a candidate at all;
            ``False`` when a model was asked and its call failed or its answer
            was unusable.
        reason: The fixed refusal text for a remote caller.
    """

    def __init__(self, *, unavailable: bool) -> None:
        """Record which of the two refusals this is.

        Args:
            unavailable: Whether no route could be asked at all.
        """
        self.unavailable = unavailable
        self.reason = (
            LIMINAL_MODEL_UNAVAILABLE_REASON
            if unavailable
            else LIMINAL_JUDGMENT_FAILED_REASON
        )
        super().__init__(self.reason)


@dataclass(frozen=True)
class Passage:
    """One fragment as a judgment prompt shows it.

    Attributes:
        fragment: Its metadata; the tier decides which routes may see it.
        body: Its prose.
    """

    fragment: Fragment
    body: str


@dataclass(frozen=True)
class Verdict:
    """A model's yes, with its own one-sentence reason.

    Attributes:
        fragment_ids: The passage judged, or the two of a pair.
        reason: What the model said is being decided, or the tension.
        model: The model identifier that judged it.
    """

    fragment_ids: tuple[str, ...]
    reason: str
    model: str


@dataclass(frozen=True)
class Tension:
    """One surfaced paradox a draft is checked against (#2250).

    Attributes:
        description: The paradox as the model that found it stated it.
        tiers: Every privacy tier the prompt's text stands on: the draft's
            cited fragments and the paradox's own. A route must admit each.
    """

    description: str
    tiers: frozenset[PrivacyTier]


@dataclass(frozen=True)
class Preservation:
    """A model's answers on which tensions a draft flattened (#2250).

    Attributes:
        judged: Indices of the tensions a model answered for, yes or no. A
            tension no route could see is absent: it was never asked.
        flattened: Index to the model's one-sentence reason, for each tension
            it says the draft flattened.
    """

    judged: frozenset[int]
    flattened: dict[int, str]


@dataclass(frozen=True)
class Glossing:
    """A model's answers on which terms a draft leaves unglossed (#2162).

    Attributes:
        judged: Indices of the terms a model answered for, yes or no.
        unglossed: Index to the model's one-sentence reason, for each term
            it says the draft uses without a gloss.
    """

    judged: frozenset[int]
    unglossed: dict[int, str]


_ItemT = TypeVar("_ItemT")


@dataclass
class LiminalJudge:
    """Asks a model which passages record decisions, which pairs contradict.

    Routes are resolved on first use.

    Attributes:
        resolve_routes: Returns the routes this judge may use, in preference
            order. An empty answer means every judgment is refused.
        unseen: Candidates no route was allowed to see, across all calls.
        judged: Ids of the passages a model answered for in :meth:`decisions`,
            yes or no. Only these may be recorded as judged: a passage no
            route saw was never asked, and its silence is not a no.
    """

    resolve_routes: Callable[[], tuple[NamingRoute, ...]]
    unseen: int = 0
    judged: set[str] = field(default_factory=set)
    _routes: tuple[NamingRoute, ...] | None = field(
        default=None, init=False, repr=False
    )

    @classmethod
    def of(cls, *routes: NamingRoute) -> LiminalJudge:
        """Return a judge over fixed, already-built *routes*.

        Args:
            *routes: The routes, in preference order.

        Returns:
            The judge.
        """
        return cls(resolve_routes=lambda: routes)

    @property
    def routes(self) -> tuple[NamingRoute, ...]:
        """The routes this judge may use, resolved once."""
        if self._routes is None:
            self._routes = self.resolve_routes()
        return self._routes

    def decisions(self, passages: Sequence[Passage]) -> list[Verdict]:
        """Return a verdict for each passage the model says records a decision.

        Args:
            passages: The candidates.

        Returns:
            The decisions, in input order.

        Raises:
            LiminalJudgmentRefusedError: When no route may see a candidate,
                or a call failed or came back unusable.
        """
        found: list[Verdict] = []
        for route, items in self._assign([(p,) for p in passages], _admits_passages):
            for start in range(0, len(items), DECISION_BATCH):
                batch = [item[0] for item in items[start : start + DECISION_BATCH]]
                notes = "\n\n".join(
                    f"Note {n}\nTitle: {p.fragment.title}\n{_excerpt(p.body)}"
                    for n, p in enumerate(batch, 1)
                )
                verdicts = _ask(
                    route,
                    DECISION_PROMPT.format(notes=notes),
                    _DECISION,
                    len(batch),
                    _tiers_of(batch),
                )
                self.judged.update(p.fragment.id for p in batch)
                for index, reason in verdicts:
                    found.append(
                        Verdict(
                            (batch[index].fragment.id,), reason, route.provider.model
                        )
                    )
        return found

    def contradictions(self, pairs: Sequence[tuple[Passage, Passage]]) -> list[Verdict]:
        """Return a verdict for each pair the model says contradicts itself.

        Args:
            pairs: The candidate pairs.

        Returns:
            The contradictions, in input order.

        Raises:
            LiminalJudgmentRefusedError: When no route may see a candidate,
                or a call failed or came back unusable.
        """
        return self._pair_verdicts(pairs, CONTRADICTION_PROMPT, _CONTRADICTION)

    def coincidences(self, pairs: Sequence[tuple[Passage, Passage]]) -> list[Verdict]:
        """Return a verdict for each pair the model calls a meaningful coincidence.

        The synchronicity report's question (#2238): two passages written on
        different platforms, a month or more apart, whose vectors lie close.

        Args:
            pairs: The candidate pairs.

        Returns:
            The coincidences, in input order, each with the shared meaning.

        Raises:
            LiminalJudgmentRefusedError: When no route may see a candidate,
                or a call failed or came back unusable.
        """
        return self._pair_verdicts(pairs, COINCIDENCE_PROMPT, _COINCIDENCE)

    def _pair_verdicts(
        self,
        pairs: Sequence[tuple[Passage, Passage]],
        prompt: str,
        shape: _Verdict,
    ) -> list[Verdict]:
        """Ask *prompt* of *pairs*, batch by batch, and return the yeses.

        Args:
            pairs: The candidate pairs.
            prompt: The pair prompt, with a ``{pairs}`` slot.
            shape: What one pair's verdict holds.

        Returns:
            One verdict per pair the model said yes to, in input order.

        Raises:
            LiminalJudgmentRefusedError: When no route may see a candidate,
                or a call failed or came back unusable.
        """
        found: list[Verdict] = []
        for route, items in self._assign(pairs, _admits_passages):
            for start in range(0, len(items), PAIR_BATCH):
                batch = items[start : start + PAIR_BATCH]
                listing = "\n\n".join(
                    f"Pair {n}\nPassage A: {_excerpt(pair[0].body)}\n"
                    f"Passage B: {_excerpt(pair[1].body)}"
                    for n, pair in enumerate(batch, 1)
                )
                verdicts = _ask(
                    route,
                    prompt.format(pairs=listing),
                    shape,
                    len(batch),
                    _tiers_of(chain.from_iterable(batch)),
                )
                for index, reason in verdicts:
                    a, b = batch[index][0], batch[index][1]
                    found.append(
                        Verdict(
                            (a.fragment.id, b.fragment.id),
                            reason,
                            route.provider.model,
                        )
                    )
        return found

    def flattened(self, draft: str, tensions: Sequence[Tension]) -> Preservation:
        """Ask which *tensions* the *draft* flattens to one side (#2250).

        Args:
            draft: The drafted body.
            tensions: The surfaced paradoxes it is checked against.

        Returns:
            Which tensions were judged, and the flattened ones with reasons.

        Raises:
            LiminalJudgmentRefusedError: When no route may see any tension,
                or a call failed or came back unusable.
        """
        listed = [
            (index, _line(tension.description), tension.tiers)
            for index, tension in enumerate(tensions)
        ]
        judged, flattened = self._read_draft(draft, listed, _PRESERVATION_QUESTION)
        return Preservation(judged=judged, flattened=flattened)

    def unglossed(
        self,
        draft: str,
        terms: Sequence[OntologyTerm],
        tiers: frozenset[PrivacyTier],
    ) -> Glossing:
        """Ask which bespoke *terms* the *draft* uses without a gloss (#2162).

        Every term is asked about: whether the draft uses one at all is part
        of the judgment, so no surface-form match decides what the model sees.

        Args:
            draft: The drafted body.
            terms: The registered ontology terms.
            tiers: Every privacy tier the draft's cited text stands on; a
                route must admit each.

        Returns:
            Which terms were judged, and the unglossed ones with reasons.

        Raises:
            LiminalJudgmentRefusedError: When no route may see the draft, or
                a call failed or came back unusable.
        """
        listed = [(index, _term_line(term), tiers) for index, term in enumerate(terms)]
        judged, unglossed = self._read_draft(draft, listed, _GLOSS_QUESTION)
        return Glossing(judged=judged, unglossed=unglossed)

    def _read_draft(
        self,
        draft: str,
        listed: list[tuple[int, str, frozenset[PrivacyTier]]],
        question: _DraftQuestion,
    ) -> tuple[frozenset[int], dict[int, str]]:
        """Ask *question* about each listed item of a draft, in batches.

        Args:
            draft: The drafted body.
            listed: ``(index, line shown, tiers it stands on)`` per item.
            question: How the judgment is asked and answered.

        Returns:
            The indices judged, and each yes's index with its reason.

        Raises:
            LiminalJudgmentRefusedError: When no route may see any item, or
                a call failed or came back unusable.
        """
        judged: set[int] = set()
        said: dict[int, str] = {}
        text = " ".join(draft.split())[:MAX_DRAFT_CHARS]
        for route, items in self._assign(listed, _admits_listed):
            for start in range(0, len(items), question.batch):
                batch = items[start : start + question.batch]
                listing = "\n\n".join(
                    f"{question.header} {n}\n{line}"
                    for n, (_index, line, _tiers) in enumerate(batch, 1)
                )
                verdicts = _ask(
                    route,
                    question.prompt.format(**{"draft": text, question.slot: listing}),
                    _Verdict(question.header.lower(), question.flag, "reason"),
                    len(batch),
                    frozenset().union(*(tiers for _index, _line, tiers in batch)),
                )
                judged.update(index for index, _line_shown, _tiers in batch)
                for position, reason in verdicts:
                    said[batch[position][0]] = reason
        return frozenset(judged), said

    def _assign(
        self,
        items: Sequence[_ItemT],
        admitted: Callable[[NamingRoute, _ItemT], bool],
    ) -> list[tuple[NamingRoute, list[_ItemT]]]:
        """Group *items* by the first route *admitted* says may see one.

        Args:
            items: Candidates: a passage, a pair, or a numbered tension.
            admitted: Whether a route may be shown one candidate's text.

        Returns:
            ``(route, items)`` per route that received any, in route order.

        Raises:
            LiminalJudgmentRefusedError: When there are items and no route may
                see any of them.
        """
        if not items:
            return []
        groups: dict[int, list[_ItemT]] = {}
        for item in items:
            index = next(
                (i for i, route in enumerate(self.routes) if admitted(route, item)),
                None,
            )
            if index is None:
                self.unseen += 1
                continue
            groups.setdefault(index, []).append(item)
        if not groups:
            raise LiminalJudgmentRefusedError(unavailable=True)
        return [(self.routes[i], groups[i]) for i in sorted(groups)]


def _admits_passages(route: NamingRoute, item: tuple[Passage, ...]) -> bool:
    """Return whether *route* may see every passage a decision or pair shows."""
    return all(route.admits(passage.fragment) for passage in item)


def _admits_listed(
    route: NamingRoute, item: tuple[int, str, frozenset[PrivacyTier]]
) -> bool:
    """Return whether *route* may see every tier a listed draft item stands on."""
    return all(route.admits_tier(tier) for tier in item[2])


def _tiers_of(passages: Iterable[Passage]) -> frozenset[PrivacyTier]:
    """Return the tiers of the notes *passages* are from."""
    return frozenset(passage.fragment.privacy_tier for passage in passages)


def _term_line(term: OntologyTerm) -> str:
    """Return how a glossing prompt lists *term*: its forms and its meaning."""
    forms = ", ".join((term.label, *term.aliases))
    return f"{forms}: {term.gloss_seed}"


def _excerpt(body: str) -> str:
    """Return *body* with whitespace folded, cut to :data:`MAX_EXCERPT_CHARS`."""
    return " ".join(body.split())[:MAX_EXCERPT_CHARS]


def _ask(
    route: NamingRoute,
    prompt: str,
    shape: _Verdict,
    count: int,
    tiers: frozenset[PrivacyTier],
) -> list[tuple[int, str]]:
    """Send *prompt* to *route* and return the yeses in its answer.

    Args:
        route: The route to ask.
        prompt: The whole prompt.
        shape: What one candidate's verdict holds.
        count: How many candidates the prompt carries.
        tiers: Every privacy tier the prompt's text stands on, which the call
            says to a provider that must know (#2644).

    Returns:
        ``(0-based index, reason)`` for every yes, in number order.

    Raises:
        LiminalJudgmentRefusedError: When the call failed or the answer is
            unusable.
    """
    with route.saying(tiers):
        answer = _answer(route, prompt, _verdict_schema(shape, count), count)
    try:
        return _verdicts(answer.text, shape, count)
    except LiminalJudgmentRefusedError:
        # The stop reason only: the answer quotes the owner's notes.
        logger.warning(
            "A liminal judgment answer was unusable (stopped: %s)", answer.stop_reason
        )
        raise


def _answer(
    route: NamingRoute, prompt: str, schema: JSONSchema, count: int
) -> Completion:
    """Send *prompt* to *route*, with room for *count* verdicts; refuse on failure."""
    try:
        return complete_json(
            route.provider,
            prompt,
            schema=schema,
            max_tokens=max(ANSWER_MAX_TOKENS, count * VERDICT_MAX_TOKENS),
        )
    except PROVIDER_CALL_FAILURES as exc:
        logger.warning("A liminal judgment call failed: %s", type(exc).__name__)
        raise LiminalJudgmentRefusedError(unavailable=False) from None


def _verdict_schema(shape: _Verdict, count: int) -> JSONSchema:
    """Return the shape of an answer with one verdict for each candidate.

    Each entry's number is fixed, so a model held to this can't leave a
    candidate out or answer one twice (#2432).

    Args:
        shape: What one candidate's verdict holds.
        count: How many candidates the prompt carries.

    Returns:
        The schema :func:`_verdicts` parses.
    """
    entries = [shape.schema(number) for number in range(1, count + 1)]
    verdicts = {
        "type": "array",
        "prefixItems": entries,
        "minItems": count,
        "maxItems": count,
    }
    return object_schema({"verdicts": verdicts})


def _verdicts(text: str, shape: _Verdict, count: int) -> list[tuple[int, str]]:
    """Return ``(0-based index, reason)`` for every yes in a verdict answer.

    Every candidate must be answered exactly once, as *shape* says; an answer
    that leaves one out, repeats one or is not the JSON asked for refuses, so
    a silent model never reads as a run of noes.

    Args:
        text: The completion text.
        shape: What one candidate's verdict holds.
        count: How many candidates the prompt carried.

    Returns:
        The yeses, in number order, each with its one-line reason.

    Raises:
        LiminalJudgmentRefusedError: When the answer is unusable.
    """
    answered: dict[int, tuple[bool, str]] = {}
    for verdict in _verdict_list(text):
        number, said, reason = _one_verdict(verdict, shape, count)
        if number in answered:
            raise LiminalJudgmentRefusedError(unavailable=False)
        answered[number] = (said, reason)
    if len(answered) != count:
        raise LiminalJudgmentRefusedError(unavailable=False)
    return [(n - 1, reason) for n, (said, reason) in sorted(answered.items()) if said]


def _verdict_list(text: str) -> list[object]:
    """Return the ``verdicts`` list of an answer, or refuse.

    Args:
        text: The completion text.

    Returns:
        The raw verdict entries.

    Raises:
        LiminalJudgmentRefusedError: When the answer holds no such list.
    """
    match = _JSON_OBJECT_RE.search(text)
    try:
        decoded = json.loads(match.group(0)) if match is not None else None
    except json.JSONDecodeError:
        decoded = None
    verdicts = decoded.get("verdicts") if isinstance(decoded, dict) else None
    if not isinstance(verdicts, list):
        raise LiminalJudgmentRefusedError(unavailable=False)
    return verdicts


def _one_verdict(verdict: object, shape: _Verdict, count: int) -> tuple[int, bool, str]:
    """Return ``(number, yes, reason)`` for one verdict entry, or refuse.

    Args:
        verdict: One entry of the ``verdicts`` list.
        shape: What it should hold.
        count: How many candidates the prompt carried.

    Returns:
        The candidate's 1-based number, the model's answer and its reason, or
        what it read when it gave none.

    Raises:
        LiminalJudgmentRefusedError: When the entry is not a well-formed
            verdict for a candidate the prompt carried.
    """
    if not isinstance(verdict, dict):
        raise LiminalJudgmentRefusedError(unavailable=False)
    number = verdict.get(shape.number)
    if (
        not isinstance(number, int)
        or isinstance(number, bool)
        or not 1 <= number <= count
    ):
        raise LiminalJudgmentRefusedError(unavailable=False)
    yes = shape.is_yes(verdict.get(shape.answer))
    read = "; ".join(filter(None, (_line(verdict.get(k)) for k in shape.said_first)))
    return number, yes, _line(verdict.get(shape.reason)) or _line(read)


def _line(value: object) -> str:
    """Return *value* as one clean line of at most :data:`MAX_REASON_CHARS`."""
    if not isinstance(value, str):
        return ""
    return " ".join(value.split())[:MAX_REASON_CHARS].strip()


def liminal_judge_from_config(
    config: CreekConfig,
    *,
    admit: Callable[[LLMProvider], bool] | None = None,
) -> LiminalJudge:
    """Build the judge from the vault's model routing."""
    return LiminalJudge(
        resolve_routes=lambda: stage_routes(
            config, stage=LIMINAL_JUDGE_STAGE, admit=admit
        )
    )
