"""Asks a model whether a note is about something its writer has given up.

Whether a note lets go of an idea or a plan is a judgment, so a model makes
it. ``creek compost scan`` asks about every note it may read (#2479). It used
to ask only about notes that scored close to a few example passages, and
almost none did: of twelve made-up notes about abandoned plans the closest
scored 0.38 against a floor of 0.6, and ordinary notes scored the same.

A note about something given up is filed in ``10-Liminal/Compost``. One the
model answers both ways about goes to the review queue
(``10-Liminal/Compost/Review``) for its writer to decide.

:class:`SupportsVerifyCompost` lets a caller take either the real
:class:`LLMCompostVerifier` or a deterministic stub in tests.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Final, Protocol

from creek.classify.llm.providers import PROVIDER_CALL_FAILURES
from creek.classify.structured import complete_json, object_schema, text_schema
from creek.generate.liminal_judge import (
    ANSWER_MAX_TOKENS,
    MAX_EXCERPT_CHARS,
    MAX_REASON_CHARS,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

    from creek.classify.llm.base import LLMProvider
    from creek.classify.structured import JSONSchema

logger = logging.getLogger(__name__)


class CompostVerdict(StrEnum):
    """Three-state verifier outcome.

    ``YES`` and ``NO`` are decisive; ``AMBIGUOUS`` routes the fragment
    to a review queue for human triage rather than the canonical
    compost folder.
    """

    YES = "yes"
    NO = "no"
    AMBIGUOUS = "ambiguous"


@dataclass(frozen=True)
class CompostVerifierResult:
    """One verifier verdict for one fragment.

    Attributes:
        verdict: Decisive yes/no or ambiguous.
        reasoning: One-sentence explanation surfaced in the compost
            note's frontmatter (``verifier_reasoning`` key) so the
            operator can audit decisions later.
    """

    verdict: CompostVerdict
    reasoning: str


class CompostNotJudgedError(RuntimeError):
    """The model gave no usable answer about a note, so nothing is known of it."""


class SupportsVerifyCompost(Protocol):
    """Subset of verifier surface the compost tracker needs.

    Any object exposing :meth:`verify` with this signature is accepted
    by :class:`creek.generate.compost.CompostTracker`. The real verifier
    wraps any :class:`creek.classify.llm.base.LLMProvider`; tests pass a
    deterministic stub.
    """

    def verify(self, *, title: str, body: str) -> CompostVerifierResult:
        """Classify *title*/*body* as compost / not / ambiguous.

        Raises:
            CompostNotJudgedError: When no usable answer came back.
        """


COMPOST_PROMPT: Final[str] = (
    "Here is a note from one person's private journal. Answer these about it, "
    "in order:\n"
    "- plan: in a few words, the idea, plan or project of the writer's that it "
    "is about, or none.\n"
    "- happened: in one neutral sentence, what the note says became of it, and "
    "why if it says. Describe; never advise.\n"
    "- finished: was it completed? yes or no.\n"
    "- going_back: is the writer still at it, or do they mean to go back to "
    "it, in any form? yes, no or not said.\n"
    "- dropped: did the writer let it go before it was done? yes or no.\n"
    "Answer with JSON only, with your own words and choice in place of each "
    '<...>: {{"plan": "<a few words, or none>", "happened": "<one sentence>", '
    '"finished": "<yes or no>", "going_back": "<yes, no or not said>", '
    '"dropped": "<yes or no>"}}\n\n'
    "Title: {title}\n{body}"
)
"""The questions asked about each note.

Asked outright whether a note is about something given up, a small model says
yes to far too much: ``llama3.2:3b`` said it of a finished quilt and a
long weekend, 18 of 43 ordinary notes. These ask only what the note says, and
:func:`_verdict` draws the conclusion.
"""

_CHOICES: Final[dict[str, tuple[str, ...]]] = {
    "finished": ("yes", "no"),
    "going_back": ("yes", "no", "not said"),
    "dropped": ("yes", "no"),
}
"""The questions with a fixed set of answers."""

_SCHEMA: Final[JSONSchema] = object_schema(
    {
        "plan": text_schema(MAX_REASON_CHARS),
        "happened": text_schema(MAX_REASON_CHARS),
        **{
            question: {"type": "string", "enum": list(answers)}
            for question, answers in _CHOICES.items()
        },
    }
)
"""The shape of the answer."""

_JSON_OBJECT_RE: Final[re.Pattern[str]] = re.compile(r"\{.*\}", re.DOTALL)
"""The outermost JSON object in an answer wrapped in prose or fences."""


def _line(value: object) -> str:
    """Return *value* as one clean line of at most :data:`MAX_REASON_CHARS`."""
    if not isinstance(value, str):
        return ""
    return " ".join(value.split())[:MAX_REASON_CHARS].strip()


def _verdict(plan: str, said: Mapping[str, str]) -> CompostVerdict:
    """Draw the verdict from what the model read in a note.

    Dropped, not finished and not to be gone back to is given up. Answers that
    point both ways, such as "dropped" and "finished", or "not going back" and
    "not dropped", are for the writer to settle.

    Args:
        plan: What the note is about, as the model named it.
        said: The answer to each of :data:`_CHOICES`.

    Returns:
        The verdict.
    """
    if plan.strip(" .").lower() in {"", "none"}:
        return CompostVerdict.NO
    unfinished = said["finished"] == "no"
    if said["dropped"] == "yes":
        settled = unfinished and said["going_back"] != "yes"
        return CompostVerdict.YES if settled else CompostVerdict.AMBIGUOUS
    if unfinished and said["going_back"] == "no":
        return CompostVerdict.AMBIGUOUS
    return CompostVerdict.NO


def _parse_answer(text: str) -> CompostVerifierResult:
    """Read a model's answer about one note.

    Args:
        text: The completion text.

    Returns:
        The verdict, with what the model says became of the plan or, when it
        says nothing of that, the plan.

    Raises:
        CompostNotJudgedError: When the answer is not the JSON asked for. It
            is no verdict of any kind, so the note is not filed anywhere.
    """
    match = _JSON_OBJECT_RE.search(text)
    try:
        answer = json.loads(match.group(0)) if match is not None else None
    except json.JSONDecodeError:
        answer = None
    if not isinstance(answer, dict):
        answer = {}
    said = {question: _line(answer.get(question)) for question in _CHOICES}
    if any(said[question] not in answers for question, answers in _CHOICES.items()):
        logger.warning("A compost judgment answer was unusable")
        msg = "the model's answer was not the one asked for"
        raise CompostNotJudgedError(msg)
    plan = _line(answer.get("plan"))
    return CompostVerifierResult(
        verdict=_verdict(plan, said),
        reasoning=_line(answer.get("happened")) or plan or "(no reason)",
    )


class LLMCompostVerifier:
    """The real :class:`SupportsVerifyCompost`, for any provider (#667)."""

    def __init__(self, provider: LLMProvider) -> None:
        """Initialise the verifier.

        Args:
            provider: A constructed :class:`LLMProvider`. The caller builds it
                via the model router's ``generation`` stage and checks that it
                is ready.
        """
        self._provider = provider

    def verify(self, *, title: str, body: str) -> CompostVerifierResult:
        """Ask the model about one note.

        Args:
            title: The note's title.
            body: Its text, of which the first :data:`MAX_EXCERPT_CHARS` are
                sent, as the other reports do.

        Returns:
            The verdict and its reason.

        Raises:
            CompostNotJudgedError: When the call failed or the answer is
                unusable.
        """
        prompt = COMPOST_PROMPT.format(
            title=title.strip() or "(untitled)",
            body=" ".join(body.split())[:MAX_EXCERPT_CHARS],
        )
        try:
            answer = complete_json(
                self._provider, prompt, schema=_SCHEMA, max_tokens=ANSWER_MAX_TOKENS
            )
        except PROVIDER_CALL_FAILURES as exc:
            logger.warning("A compost judgment call failed: %s", type(exc).__name__)
            msg = f"the call failed: {type(exc).__name__}"
            raise CompostNotJudgedError(msg) from None
        return _parse_answer(answer.text)
