"""The model's half of the decisions and paradox reports (#2160).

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
about and is counted in :attr:`LiminalJudge.unseen`.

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
from typing import TYPE_CHECKING, Final

from creek.classify.llm.providers import PROVIDER_CALL_FAILURES
from creek.link.cluster_names import NamingRoute, stage_routes

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from creek.classify.llm.base import LLMProvider
    from creek.config import CreekConfig
    from creek.models import Fragment

logger = logging.getLogger(__name__)


LIMINAL_JUDGE_STAGE: Final[str] = "classification"
"""The routing stage these judgments are asked of: a reading of vault content."""

LIMINAL_MODEL_UNAVAILABLE_REASON: Final[str] = "no model available to judge the report"
"""Why a decisions or paradox report refused: no route could see a candidate."""

LIMINAL_JUDGMENT_FAILED_REASON: Final[str] = "the report's judgment failed"
"""Why a decisions or paradox report refused: a model call failed or was unusable."""

DECISION_BATCH: Final[int] = 10
"""Passages one decision prompt carries."""

PAIR_BATCH: Final[int] = 6
"""Pairs one contradiction prompt carries."""

MAX_EXCERPT_CHARS: Final[int] = 1500
"""Characters of one passage a prompt carries."""

MAX_REASON_CHARS: Final[int] = 300
"""Longest reason or tension description kept."""

ANSWER_MAX_TOKENS: Final[int] = 1024
"""Completion ceiling for one judgment call."""

DECISION_PROMPT: Final[str] = (
    "You read notes from one person's private journal. For each note, say "
    "whether the writer is in the middle of making a real decision of their "
    "own: weighing options, choosing between paths, deciding whether to act. "
    "A note that only mentions a past choice, or someone else's, is not one.\n"
    "For each note that is, give one neutral sentence naming what is being "
    "decided. Describe; never advise, rank the options or urge a choice.\n"
    'Answer with JSON only: {{"verdicts": [{{"note": 1, "decision": true, '
    '"reason": ""}}]}}, one verdict for every note.\n\n'
    "{notes}"
)
"""The decision prompt."""

CONTRADICTION_PROMPT: Final[str] = (
    "You read pairs of passages written by the same person. For each pair, "
    "say whether the two take contradictory stances on the same matter: one "
    "holds what the other denies or reverses. Passages that merely share a "
    "topic, or differ in mood, are not a contradiction.\n"
    "For each pair that is, give one neutral sentence naming the tension. "
    "Never resolve it, judge either side or advise.\n"
    'Answer with JSON only: {{"verdicts": [{{"pair": 1, "contradiction": true, '
    '"tension": ""}}]}}, one verdict for every pair.\n\n'
    "{pairs}"
)
"""The contradiction prompt."""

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
        for route, items in self._assign([(p,) for p in passages]):
            for start in range(0, len(items), DECISION_BATCH):
                batch = [item[0] for item in items[start : start + DECISION_BATCH]]
                notes = "\n\n".join(
                    f"Note {n}\nTitle: {p.fragment.title}\n{_excerpt(p.body)}"
                    for n, p in enumerate(batch, 1)
                )
                answer = _ask(route, DECISION_PROMPT.format(notes=notes))
                verdicts = _verdicts(answer, "note", "decision", "reason", len(batch))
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
        found: list[Verdict] = []
        for route, items in self._assign(pairs):
            for start in range(0, len(items), PAIR_BATCH):
                batch = items[start : start + PAIR_BATCH]
                listing = "\n\n".join(
                    f"Pair {n}\nPassage A: {_excerpt(pair[0].body)}\n"
                    f"Passage B: {_excerpt(pair[1].body)}"
                    for n, pair in enumerate(batch, 1)
                )
                answer = _ask(route, CONTRADICTION_PROMPT.format(pairs=listing))
                for index, tension in _verdicts(
                    answer, "pair", "contradiction", "tension", len(batch)
                ):
                    a, b = batch[index][0], batch[index][1]
                    found.append(
                        Verdict(
                            (a.fragment.id, b.fragment.id),
                            tension,
                            route.provider.model,
                        )
                    )
        return found

    def _assign(
        self, items: Sequence[tuple[Passage, ...]]
    ) -> list[tuple[NamingRoute, list[tuple[Passage, ...]]]]:
        """Group *items* by the first route that may see every passage in one.

        Args:
            items: Candidates, each the one passage or the pair it shows.

        Returns:
            ``(route, items)`` per route that received any, in route order.

        Raises:
            LiminalJudgmentRefusedError: When there are items and no route may
                see any of them.
        """
        if not items:
            return []
        groups: dict[int, list[tuple[Passage, ...]]] = {}
        for item in items:
            index = next(
                (
                    i
                    for i, route in enumerate(self.routes)
                    if all(route.admits(p.fragment) for p in item)
                ),
                None,
            )
            if index is None:
                self.unseen += 1
                continue
            groups.setdefault(index, []).append(item)
        if not groups:
            raise LiminalJudgmentRefusedError(unavailable=True)
        return [(self.routes[i], groups[i]) for i in sorted(groups)]


def _excerpt(body: str) -> str:
    """Return *body* with whitespace folded, cut to :data:`MAX_EXCERPT_CHARS`."""
    return " ".join(body.split())[:MAX_EXCERPT_CHARS]


def _ask(route: NamingRoute, prompt: str) -> str:
    """Send *prompt* to *route*; refuse on a failed call."""
    try:
        return route.provider.complete(prompt, max_tokens=ANSWER_MAX_TOKENS).text
    except PROVIDER_CALL_FAILURES as exc:
        logger.warning("A liminal judgment call failed: %s", type(exc).__name__)
        raise LiminalJudgmentRefusedError(unavailable=False) from None


def _verdicts(
    text: str, key: str, flag: str, reason_key: str, count: int
) -> list[tuple[int, str]]:
    """Return ``(0-based index, reason)`` for every yes in a verdict answer.

    Every candidate must be answered exactly once with a boolean; an answer
    that leaves one out, repeats one or is not the JSON asked for refuses, so
    a silent model never reads as a run of noes.

    Args:
        text: The completion text.
        key: ``"note"`` or ``"pair"``, the 1-based number field.
        flag: ``"decision"`` or ``"contradiction"``, the boolean field.
        reason_key: ``"reason"`` or ``"tension"``.
        count: How many candidates the prompt carried.

    Returns:
        The yeses, in number order, each with its one-line reason.

    Raises:
        LiminalJudgmentRefusedError: When the answer is unusable.
    """
    answered: dict[int, tuple[bool, str]] = {}
    for verdict in _verdict_list(text):
        number, said, reason = _one_verdict(verdict, (key, flag, reason_key), count)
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


def _one_verdict(
    verdict: object, keys: tuple[str, str, str], count: int
) -> tuple[int, bool, str]:
    """Return ``(number, yes, reason)`` for one verdict entry, or refuse.

    Args:
        verdict: One entry of the ``verdicts`` list.
        keys: The number, boolean and reason field names.
        count: How many candidates the prompt carried.

    Returns:
        The candidate's 1-based number, the model's answer and its reason.

    Raises:
        LiminalJudgmentRefusedError: When the entry is not a well-formed
            verdict for a candidate the prompt carried.
    """
    key, flag, reason_key = keys
    if not isinstance(verdict, dict):
        raise LiminalJudgmentRefusedError(unavailable=False)
    number, said = verdict.get(key), verdict.get(flag)
    if (
        not isinstance(number, int)
        or isinstance(number, bool)
        or not 1 <= number <= count
        or not isinstance(said, bool)
    ):
        raise LiminalJudgmentRefusedError(unavailable=False)
    return number, said, _line(verdict.get(reason_key))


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
