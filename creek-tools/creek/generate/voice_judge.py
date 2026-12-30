"""The model's half of the voice reports (#2161).

Which passages show a register best, and which metaphor families, rhetorical
moves, coinages and borrowed terms a corpus carries, are judgments, so only a
model makes them (epic #2155: "I'd rather fail than pass on keywords and
rules"). The hand-weighted exemplar score, the keyword metaphor and rhetoric
families, the tradition glossaries and coinage-by-absence-from-a-word-list
that used to make them are deleted; this module is what replaced them. The
sentence, paragraph and punctuation measurements stay deterministic in
:mod:`creek.generate.voice`.

Routes and privacy
------------------

:class:`VoiceJudge` holds the routes a pass may use
(:func:`creek.link.cluster_names.stage_routes` for :data:`VOICE_JUDGE_STAGE`,
and on ``/v1`` the writer's relayed key first). Each candidate's **own** tier
is asked of :func:`~creek.classify.llm.router.refuses_off_device` through
:meth:`~creek.link.cluster_names.NamingRoute.admits` before any prompt is
built, so an INTIMATE passage only ever reaches an intimate-eligible route.
That is in addition to, never instead of, the collector's own gates: the
tier ceiling, the ``allow_intimate`` consent gate and the sample filename
guard run before a passage becomes a candidate at all.

Refusal
-------

A register no route may see, or one whose call failed or came back
unusable, raises :class:`VoiceJudgmentRefusedError`; nothing is guessed in its
place. Every quotation the model returns is checked against the passage it
names and dropped when it is not there verbatim, so nothing a model invents
is written as the writer's own words, and an item with no surviving
quotation is dropped with it.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Final

from creek.classify.llm.providers import (
    PROVIDER_CALL_FAILURES,
    RequestKeyRejectedError,
)
from creek.classify.structured import complete_json, object_schema, text_schema
from creek.link.cluster_names import NamingRoute, stage_routes

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    from creek.classify.llm.base import LLMProvider
    from creek.classify.structured import JSONSchema
    from creek.config import CreekConfig
    from creek.generate.voice import Exemplar

logger = logging.getLogger(__name__)

VOICE_JUDGE_STAGE: Final[str] = "classification"
"""The routing stage the voice judgment is asked of.

Reading the owner's corpus to describe it is a judgment over vault content,
as classification and cluster naming are, so it rides the route the operator
configured (and, on a managed vault, pinned) for reading that content.
"""

VOICE_MODEL_UNAVAILABLE_REASON: Final[str] = "no model available to judge the voice"
"""Why a voice report refused: no route could see the corpus (#2161).

Fixed text, never a provider's message. The ``/v1`` job worker matches it
exactly to publish ``failure_code: "inference_unavailable"``.
"""

VOICE_JUDGMENT_FAILED_REASON: Final[str] = "the voice judgment failed"
"""Why a voice report refused: a model was asked and its call failed (#2161).

Fixed text; a ``/v1`` job ending on it fails with no ``failure_code``, as any
transient fault does.
"""

MAX_RANK_CANDIDATES: Final[int] = 40
"""Candidates one ranking prompt carries; a larger register is ranked in rounds."""

MAX_EXTRACT_PASSAGES: Final[int] = 10
"""Passages one extraction prompt carries; a larger corpus is read in batches."""

MAX_RANK_EXCERPT_CHARS: Final[int] = 700
"""Characters of one candidate a ranking prompt carries."""

MAX_EXTRACT_EXCERPT_CHARS: Final[int] = 2400
"""Characters of one passage an extraction prompt carries."""

RANK_MAX_TOKENS: Final[int] = 256
"""Completion ceiling for one ranking call: a list of numbers."""

EXTRACT_MAX_TOKENS: Final[int] = 2048
"""Completion ceiling for one extraction call."""

MAX_LABEL_CHARS: Final[int] = 60
"""Longest domain, term, move or tradition name kept."""

MAX_GLOSS_CHARS: Final[int] = 240
"""Longest description or gloss kept."""

MAX_QUOTE_CHARS: Final[int] = 600
"""Longest quotation kept; a longer one is not a sentence."""

RANK_PROMPT: Final[str] = (
    "You choose writing samples that show one person's voice in the "
    '"{register}" register. Below are {count} passages from their own notes, '
    'each headed "Candidate N" with the audience it was written for.\n'
    "Pick at most {limit} that most clearly and characteristically show how "
    "this person writes in this register: whole thoughts, in their own settled "
    "voice. When two are equally strong, prefer the one written for an "
    "audience (open).\n"
    'Answer with JSON only: {{"ranked": [candidate numbers, best first]}}. '
    'Answer {{"ranked": []}} if none of them shows the register.\n\n'
    "{candidates}"
)
"""The ranking prompt."""

EXTRACT_PROMPT: Final[str] = (
    "You study one person's own writing to describe their voice. Below are "
    '{count} passages, each headed "Note N".\n'
    "Report only what the passages really show:\n"
    "- metaphor_families: figurative domains the writer draws on (for example "
    "water, craft, war): the domain, the figurative expressions used, and "
    "quotations.\n"
    "- rhetorical_moves: characteristic argumentative or narrative moves (for "
    "example self-deprecation before an insight, holding a paradox open, "
    "calling back to an earlier point): a short name, a one-line description, "
    "and quotations.\n"
    "- coinages: words or phrases the writer invented or uses in a sense of "
    "their own: the term, a short gloss, and quotations.\n"
    "- borrowed_terms: terms taken from a named tradition (contemplative, "
    "recovery, psychological, philosophical and so on): the term, the "
    "tradition, and quotations.\n"
    "Every quotation is one sentence copied exactly from a passage, with its "
    "note number. Use empty lists where the passages show nothing.\n"
    "Answer with JSON only, in this shape:\n"
    '{{"metaphor_families": [{{"domain": "", "expressions": [""], '
    '"quotes": [{{"note": 1, "sentence": ""}}]}}], '
    '"rhetorical_moves": [{{"name": "", "description": "", "quotes": []}}], '
    '"coinages": [{{"term": "", "gloss": "", "quotes": []}}], '
    '"borrowed_terms": [{{"term": "", "tradition": "", "quotes": []}}]}}\n\n'
    "{passages}"
)
"""The extraction prompt."""

MAX_FINDINGS: Final[int] = 8
"""Entries of one kind an extraction may list, so an answer always ends."""

MAX_FINDING_QUOTES: Final[int] = 4
"""Quotations, or figurative expressions, one entry may list."""

_LABEL: Final[JSONSchema] = text_schema(MAX_LABEL_CHARS)
_GLOSS: Final[JSONSchema] = text_schema(MAX_GLOSS_CHARS)


def _array(items: JSONSchema, most: int) -> JSONSchema:
    """Return the schema of a list of at most *most* of *items*."""
    return {"type": "array", "items": items, "maxItems": most}


_QUOTES: Final[JSONSchema] = _array(
    object_schema(
        {"note": {"type": "integer"}, "sentence": text_schema(MAX_QUOTE_CHARS)}
    ),
    MAX_FINDING_QUOTES,
)


def _findings(**fields: JSONSchema) -> JSONSchema:
    """Return the schema of one section: findings with *fields* and quotations."""
    return _array(object_schema(fields | {"quotes": _QUOTES}), MAX_FINDINGS)


EXTRACT_SCHEMA: Final[JSONSchema] = object_schema(
    {
        "metaphor_families": _findings(
            domain=_LABEL, expressions=_array(_LABEL, MAX_FINDING_QUOTES)
        ),
        "rhetorical_moves": _findings(name=_LABEL, description=_GLOSS),
        "coinages": _findings(term=_LABEL, gloss=_GLOSS),
        "borrowed_terms": _findings(term=_LABEL, tradition=_LABEL),
    }
)
"""The shape :data:`EXTRACT_PROMPT` describes (#2432)."""


def _rank_schema(limit: int) -> JSONSchema:
    """Return the shape :data:`RANK_PROMPT` describes, for at most *limit*."""
    return object_schema({"ranked": _array({"type": "integer"}, limit)})


_JSON_OBJECT_RE: Final[re.Pattern[str]] = re.compile(r"\{.*\}", re.DOTALL)
"""The outermost JSON object in an answer a model wrapped in prose or fences."""

_SLUG_STRIP_RE: Final[re.Pattern[str]] = re.compile(r"[^a-z0-9]+")
"""Everything a metaphor domain loses on its way to a filename."""


class VoiceJudgmentRefusedError(RuntimeError):
    """The model judgment for one register, or the corpus, was not made.

    Attributes:
        unavailable: ``True`` when no route may see the passages at all (the
            pass cannot run on this vault); ``False`` when a model was asked
            and its call failed or its answer was unusable.
        reason: The fixed refusal text for a remote caller.
    """

    def __init__(self, *, unavailable: bool) -> None:
        """Record which of the two refusals this is.

        Args:
            unavailable: Whether no route could be asked at all.
        """
        self.unavailable = unavailable
        self.reason = (
            VOICE_MODEL_UNAVAILABLE_REASON
            if unavailable
            else VOICE_JUDGMENT_FAILED_REASON
        )
        super().__init__(self.reason)


@dataclass(frozen=True)
class Usage:
    """One quotation the model cited, verified against its passage.

    Attributes:
        fragment_id: The passage's fragment id.
        sentence: The sentence, verbatim from the passage.
    """

    fragment_id: str
    sentence: str


@dataclass(frozen=True)
class MetaphorFamily:
    """A figurative domain the model found the writer drawing on.

    Attributes:
        domain: A filename-safe slug of the domain (``"water"``, ``"craft"``).
        expressions: The figurative expressions the model named.
        usages: Verified quotations.
    """

    domain: str
    expressions: tuple[str, ...]
    usages: tuple[Usage, ...]


@dataclass(frozen=True)
class RhetoricalMove:
    """A characteristic move the model found in the writing.

    Attributes:
        name: Its short name.
        description: One line on what the move does.
        usages: Verified quotations.
    """

    name: str
    description: str
    usages: tuple[Usage, ...]


@dataclass(frozen=True)
class Coinage:
    """A word or phrase the model judged the writer's own.

    Attributes:
        term: The term, lowercased.
        gloss: What the writer means by it.
        usages: Verified quotations.
    """

    term: str
    gloss: str
    usages: tuple[Usage, ...]


@dataclass(frozen=True)
class BorrowedTerm:
    """A term the model judged borrowed from a named tradition.

    Attributes:
        term: The term, lowercased.
        tradition: The tradition the model named.
        usages: Verified quotations, which keep the writer's own spin visible.
    """

    term: str
    tradition: str
    usages: tuple[Usage, ...]


@dataclass(frozen=True)
class VoiceExtraction:
    """Everything one extraction found, merged across batches.

    Attributes:
        metaphor_families: Figurative domains.
        rhetorical_moves: Characteristic moves.
        coinages: The writer's own terms.
        borrowed_terms: Terms from named traditions.
    """

    metaphor_families: tuple[MetaphorFamily, ...] = ()
    rhetorical_moves: tuple[RhetoricalMove, ...] = ()
    coinages: tuple[Coinage, ...] = ()
    borrowed_terms: tuple[BorrowedTerm, ...] = ()


@dataclass
class VoiceJudge:
    """Ranks a register's exemplars and extracts its patterns with a model.

    Routes are resolved on first use, not at construction: building a
    provider can probe a local endpoint, and a pass over an empty corpus
    should not pay for that. A ranking is cached per register and candidate
    set, so the profile and samples halves of one voice pass ask once.

    Attributes:
        resolve_routes: Returns the routes this judge may use, in preference
            order. An empty answer means every judgment is refused.
    """

    resolve_routes: Callable[[], tuple[NamingRoute, ...]]
    _routes: tuple[NamingRoute, ...] | None = field(
        default=None, init=False, repr=False
    )
    _rankings: dict[tuple[str, frozenset[str]], tuple[int, tuple[str, ...]]] = field(
        default_factory=dict, init=False, repr=False
    )

    @classmethod
    def of(cls, *routes: NamingRoute) -> VoiceJudge:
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

    def rank(
        self, register: str, exemplars: Sequence[Exemplar], limit: int
    ) -> list[Exemplar]:
        """Return at most *limit* of *exemplars*, best first, as a model ranks them.

        Args:
            register: The canonical register the candidates share.
            exemplars: The register's candidates.
            limit: The most to return.

        Returns:
            The model's choice, best first. Empty when *exemplars* is, or
            when the model chose none.

        Raises:
            VoiceJudgmentRefusedError: When no route may see a candidate, or a
                call failed or came back unusable.
            RequestKeyRejectedError: When the writer's relayed key was refused.
        """
        if not exemplars:
            return []
        by_id = {exemplar.fragment.id: exemplar for exemplar in exemplars}
        key = (register, frozenset(by_id))
        cached = self._rankings.get(key)
        if cached is None or cached[0] < limit:
            route, shown = self._route_for(exemplars)
            ordered = sorted(shown, key=lambda exemplar: exemplar.fragment.id)
            ranked = self._rank_rounds(route, register, ordered, limit)
            cached = (limit, tuple(exemplar.fragment.id for exemplar in ranked))
            self._rankings[key] = cached
        return [by_id[fragment_id] for fragment_id in cached[1][:limit]]

    def extract(self, exemplars: Sequence[Exemplar]) -> VoiceExtraction:
        """Return the metaphors, moves, coinages and borrowings *exemplars* show.

        The passages are read in batches of :data:`MAX_EXTRACT_PASSAGES`; each
        batch's findings are merged by name.

        Args:
            exemplars: The passages to read.

        Returns:
            The merged extraction; empty when *exemplars* is.

        Raises:
            VoiceJudgmentRefusedError: When no route may see a passage, or a
                call failed or came back unusable.
            RequestKeyRejectedError: When the writer's relayed key was refused.
        """
        if not exemplars:
            return VoiceExtraction()
        route, shown = self._route_for(exemplars)
        merged = _Merger()
        for start in range(0, len(shown), MAX_EXTRACT_PASSAGES):
            batch = shown[start : start + MAX_EXTRACT_PASSAGES]
            answer = self._ask(
                route,
                EXTRACT_PROMPT.format(count=len(batch), passages=_passages(batch)),
                EXTRACT_MAX_TOKENS,
                EXTRACT_SCHEMA,
                batch,
            )
            merged.add(parse_extraction(answer, batch))
        return merged.result()

    def _route_for(
        self, exemplars: Sequence[Exemplar]
    ) -> tuple[NamingRoute, list[Exemplar]]:
        """Pick the route that may see the most passages, the first on a tie.

        Args:
            exemplars: The passages.

        Returns:
            The route and the passages it may see, in input order.

        Raises:
            VoiceJudgmentRefusedError: When no route may see any of them.
        """
        best: tuple[NamingRoute, list[Exemplar]] | None = None
        for route in self.routes:
            shown = [e for e in exemplars if route.admits(e.fragment)]
            if shown and (best is None or len(shown) > len(best[1])):
                best = (route, shown)
        if best is None:
            raise VoiceJudgmentRefusedError(unavailable=True)
        return best

    def _rank_rounds(
        self,
        route: NamingRoute,
        register: str,
        candidates: list[Exemplar],
        limit: int,
    ) -> list[Exemplar]:
        """Rank *candidates* in rounds until one prompt holds them all.

        Each round splits the pool into chunks of at most
        :data:`MAX_RANK_CANDIDATES` (never fewer than twice *limit*, so every
        round shrinks the pool) and keeps each chunk's choice.

        Args:
            route: The route to ask.
            register: The register being ranked.
            candidates: The candidates the route may see.
            limit: The most to keep.

        Returns:
            The final ranking.
        """
        chunk = max(MAX_RANK_CANDIDATES, 2 * limit)
        pool = candidates
        while len(pool) > chunk:
            pool = [
                chosen
                for start in range(0, len(pool), chunk)
                for chosen in self._rank_once(
                    route, register, pool[start : start + chunk], limit
                )
            ]
        return self._rank_once(route, register, pool, limit)

    def _rank_once(
        self,
        route: NamingRoute,
        register: str,
        candidates: list[Exemplar],
        limit: int,
    ) -> list[Exemplar]:
        """Ask the model to rank one prompt's worth of candidates.

        Args:
            route: The route to ask.
            register: The register being ranked.
            candidates: At most one chunk of candidates.
            limit: The most to keep.

        Returns:
            The chosen candidates, best first.
        """
        listing = "\n\n".join(
            f"Candidate {index} (audience: {exemplar.fragment.privacy_tier})\n"
            f"{_excerpt(exemplar.body, MAX_RANK_EXCERPT_CHARS)}".rstrip()
            for index, exemplar in enumerate(candidates, start=1)
        )
        prompt = RANK_PROMPT.format(
            register=register,
            count=len(candidates),
            limit=limit,
            candidates=listing,
        )
        answer = self._ask(
            route, prompt, RANK_MAX_TOKENS, _rank_schema(limit), candidates
        )
        return [candidates[n - 1] for n in parse_ranking(answer, len(candidates))][
            :limit
        ]

    @staticmethod
    def _ask(
        route: NamingRoute,
        prompt: str,
        max_tokens: int,
        schema: JSONSchema,
        shown: Sequence[Exemplar],
    ) -> str:
        """Send *prompt* to *route* and return the answer's text.

        Args:
            route: The route to ask.
            prompt: The prompt.
            max_tokens: The completion ceiling.
            schema: The shape of the answer.
            shown: The passages the prompt carries, whose levels the call says.

        Returns:
            The completion text.

        Raises:
            VoiceJudgmentRefusedError: When the call failed.
            RequestKeyRejectedError: When the writer's relayed key was refused.
        """
        try:
            with route.saying(exemplar.fragment.privacy_tier for exemplar in shown):
                return complete_json(
                    route.provider, prompt, schema=schema, max_tokens=max_tokens
                ).text
        except RequestKeyRejectedError:
            raise
        except PROVIDER_CALL_FAILURES as exc:
            # The type only: a provider's message can carry a URL or request.
            logger.warning("A voice judgment call failed: %s", type(exc).__name__)
            raise VoiceJudgmentRefusedError(unavailable=False) from None


def _excerpt(body: str, limit: int) -> str:
    """Return *body* with its whitespace folded, cut to *limit* characters.

    Args:
        body: A passage.
        limit: The most characters kept.

    Returns:
        The excerpt.
    """
    return " ".join(body.split())[:limit]


def _passages(batch: Sequence[Exemplar]) -> str:
    """Render one extraction batch as numbered notes.

    Args:
        batch: The passages.

    Returns:
        The prompt's passage block.
    """
    return "\n\n".join(
        f"Note {index}\n{_excerpt(exemplar.body, MAX_EXTRACT_EXCERPT_CHARS)}".rstrip()
        for index, exemplar in enumerate(batch, start=1)
    )


def _json_object(text: str) -> dict[str, object]:
    """Return the JSON object in a model's answer.

    Args:
        text: The completion text.

    Returns:
        The decoded object.

    Raises:
        VoiceJudgmentRefusedError: When the answer holds no JSON object.
    """
    match = _JSON_OBJECT_RE.search(text)
    try:
        decoded = json.loads(match.group(0)) if match is not None else None
    except json.JSONDecodeError:
        decoded = None
    if not isinstance(decoded, dict):
        logger.warning("A voice judgment answer held no JSON object")
        raise VoiceJudgmentRefusedError(unavailable=False)
    return decoded


def parse_ranking(text: str, count: int) -> list[int]:
    """Return the candidate numbers a ranking answer names, best first.

    Numbers outside ``1..count`` and repeats are dropped.

    Args:
        text: The completion text.
        count: How many candidates the prompt carried.

    Returns:
        The 1-based candidate numbers, possibly empty.

    Raises:
        VoiceJudgmentRefusedError: When the answer is not
            ``{"ranked": [numbers]}``.
    """
    ranked = _json_object(text).get("ranked")
    if not isinstance(ranked, list):
        logger.warning("A voice ranking answer had no ranked list")
        raise VoiceJudgmentRefusedError(unavailable=False)
    valid = [
        number
        for number in ranked
        if isinstance(number, int)
        and not isinstance(number, bool)
        and 1 <= number <= count
    ]
    return list(dict.fromkeys(valid))


def _label(value: object, limit: int = MAX_LABEL_CHARS) -> str:
    """Return *value* as one clean line of at most *limit* characters.

    Args:
        value: A string field of the answer, or anything else.

    Returns:
        The folded, trimmed text; empty for a non-string.
    """
    if not isinstance(value, str):
        return ""
    return " ".join(value.split()).strip("\"'`*_#>[]|")[:limit].strip()


def domain_slug(value: object) -> str:
    """Return a metaphor domain as a filename-safe slug.

    The domain names a note under ``07-Voice/Lexicon/Metaphors/``, and it is a
    model's text, so it is reduced to lowercase letters, digits and hyphens.

    Args:
        value: The domain the model named.

    Returns:
        The slug; empty when nothing usable is left.
    """
    return _SLUG_STRIP_RE.sub("-", _label(value).lower()).strip("-")


def _verified_usages(
    item: Mapping[str, object], batch: Sequence[Exemplar]
) -> tuple[Usage, ...]:
    """Return an item's quotations that appear verbatim in the note they name.

    Args:
        item: One finding from the answer.
        batch: The passages the prompt carried, numbered from 1.

    Returns:
        The verified usages, deduplicated in order.
    """
    quotes = item.get("quotes")
    usages: list[Usage] = []
    for quote in quotes if isinstance(quotes, list) else []:
        if not isinstance(quote, dict):
            continue
        note, sentence = (
            quote.get("note"),
            _label(quote.get("sentence"), MAX_QUOTE_CHARS),
        )
        if not isinstance(note, int) or isinstance(note, bool) or not sentence:
            continue
        if not 1 <= note <= len(batch):
            continue
        exemplar = batch[note - 1]
        usage = Usage(fragment_id=exemplar.fragment.id, sentence=sentence)
        if sentence in " ".join(exemplar.body.split()) and usage not in usages:
            usages.append(usage)
    return tuple(usages)


def _items(answer: Mapping[str, object], key: str) -> list[Mapping[str, object]]:
    """Return the object entries under *key* in an extraction answer.

    Args:
        answer: The decoded answer.
        key: One of the four section names.

    Returns:
        The entries that are objects.
    """
    value = answer.get(key)
    return (
        [item for item in value if isinstance(item, dict)]
        if isinstance(value, list)
        else []
    )


def _expressions(item: Mapping[str, object]) -> tuple[str, ...]:
    """Return a metaphor finding's expressions, cleaned and deduplicated.

    Args:
        item: One ``metaphor_families`` entry.

    Returns:
        The non-empty expressions, in order.
    """
    raw = item.get("expressions")
    labels = (_label(value) for value in (raw if isinstance(raw, list) else []))
    return tuple(dict.fromkeys(label for label in labels if label))


def _metaphors(
    answer: Mapping[str, object], batch: Sequence[Exemplar]
) -> tuple[MetaphorFamily, ...]:
    """Return the answer's metaphor families that name a domain and a usage."""
    found = (
        MetaphorFamily(
            domain=domain_slug(item.get("domain")),
            expressions=_expressions(item),
            usages=_verified_usages(item, batch),
        )
        for item in _items(answer, "metaphor_families")
    )
    return tuple(m for m in found if m.domain and m.usages)


def _moves(
    answer: Mapping[str, object], batch: Sequence[Exemplar]
) -> tuple[RhetoricalMove, ...]:
    """Return the answer's rhetorical moves that name a move and a usage."""
    found = (
        RhetoricalMove(
            name=_label(item.get("name")),
            description=_label(item.get("description"), MAX_GLOSS_CHARS),
            usages=_verified_usages(item, batch),
        )
        for item in _items(answer, "rhetorical_moves")
    )
    return tuple(m for m in found if m.name and m.usages)


def _coinages(
    answer: Mapping[str, object], batch: Sequence[Exemplar]
) -> tuple[Coinage, ...]:
    """Return the answer's coinages that name a term and a usage."""
    found = (
        Coinage(
            term=_label(item.get("term")).lower(),
            gloss=_label(item.get("gloss"), MAX_GLOSS_CHARS),
            usages=_verified_usages(item, batch),
        )
        for item in _items(answer, "coinages")
    )
    return tuple(c for c in found if c.term and c.usages)


def _borrowed(
    answer: Mapping[str, object], batch: Sequence[Exemplar]
) -> tuple[BorrowedTerm, ...]:
    """Return the answer's borrowed terms that name a term, tradition and usage."""
    found = (
        BorrowedTerm(
            term=_label(item.get("term")).lower(),
            tradition=_label(item.get("tradition")).lower(),
            usages=_verified_usages(item, batch),
        )
        for item in _items(answer, "borrowed_terms")
    )
    return tuple(b for b in found if b.term and b.tradition and b.usages)


def parse_extraction(text: str, batch: Sequence[Exemplar]) -> VoiceExtraction:
    """Return the findings of one extraction answer, each verified.

    A finding with no name, or with no quotation found verbatim in the note
    it cites, is dropped.

    Args:
        text: The completion text.
        batch: The passages the prompt carried, numbered from 1.

    Returns:
        The batch's extraction.

    Raises:
        VoiceJudgmentRefusedError: When the answer holds no JSON object.
    """
    answer = _json_object(text)
    return VoiceExtraction(
        metaphor_families=_metaphors(answer, batch),
        rhetorical_moves=_moves(answer, batch),
        coinages=_coinages(answer, batch),
        borrowed_terms=_borrowed(answer, batch),
    )


@dataclass
class _Merger:
    """Merges batch extractions by name, keeping first-seen order."""

    metaphors: dict[str, MetaphorFamily] = field(default_factory=dict)
    moves: dict[str, RhetoricalMove] = field(default_factory=dict)
    coinages: dict[str, Coinage] = field(default_factory=dict)
    borrowed: dict[tuple[str, str], BorrowedTerm] = field(default_factory=dict)

    def add(self, found: VoiceExtraction) -> None:
        """Fold one batch's findings in.

        Args:
            found: A batch's extraction.
        """
        for metaphor in found.metaphor_families:
            seen = self.metaphors.get(metaphor.domain)
            self.metaphors[metaphor.domain] = (
                metaphor
                if seen is None
                else MetaphorFamily(
                    domain=seen.domain,
                    expressions=tuple(
                        dict.fromkeys((*seen.expressions, *metaphor.expressions))
                    ),
                    usages=_joined(seen.usages, metaphor.usages),
                )
            )
        for move in found.rhetorical_moves:
            key = move.name.lower()
            prior = self.moves.get(key)
            self.moves[key] = (
                move
                if prior is None
                else RhetoricalMove(
                    prior.name, prior.description, _joined(prior.usages, move.usages)
                )
            )
        for coinage in found.coinages:
            had = self.coinages.get(coinage.term)
            self.coinages[coinage.term] = (
                coinage
                if had is None
                else Coinage(had.term, had.gloss, _joined(had.usages, coinage.usages))
            )
        for term in found.borrowed_terms:
            pair = (term.term, term.tradition)
            old = self.borrowed.get(pair)
            self.borrowed[pair] = (
                term
                if old is None
                else BorrowedTerm(
                    term.term, term.tradition, _joined(old.usages, term.usages)
                )
            )

    def result(self) -> VoiceExtraction:
        """Return everything merged so far.

        Returns:
            The merged extraction.
        """
        return VoiceExtraction(
            metaphor_families=tuple(self.metaphors.values()),
            rhetorical_moves=tuple(self.moves.values()),
            coinages=tuple(self.coinages.values()),
            borrowed_terms=tuple(self.borrowed.values()),
        )


def _joined(first: tuple[Usage, ...], second: tuple[Usage, ...]) -> tuple[Usage, ...]:
    """Return *first* then *second*'s new usages.

    Args:
        first: Usages already held.
        second: Usages to add.

    Returns:
        Both, deduplicated in order.
    """
    return tuple(dict.fromkeys((*first, *second)))


def voice_judge_from_config(
    config: CreekConfig,
    *,
    admit: Callable[[LLMProvider], bool] | None = None,
    leading: Sequence[NamingRoute] = (),
) -> VoiceJudge:
    """Build the judge a voice report uses from the vault's model routing.

    Args:
        config: The vault's own configuration.
        admit: An extra test a built provider must pass, or ``None``. The
            MCP and ``/v1`` surfaces pass the model pin here.
        leading: Routes to prefer over the configured ones — the writer's
            relayed key on ``/v1``.

    Returns:
        The judge; its routes, possibly none, are resolved on first use.
    """
    return VoiceJudge(
        resolve_routes=lambda: stage_routes(
            config, stage=VOICE_JUDGE_STAGE, admit=admit, leading=leading
        )
    )


__all__ = [
    "VOICE_JUDGE_STAGE",
    "VOICE_JUDGMENT_FAILED_REASON",
    "VOICE_MODEL_UNAVAILABLE_REASON",
    "BorrowedTerm",
    "Coinage",
    "MetaphorFamily",
    "RhetoricalMove",
    "Usage",
    "VoiceExtraction",
    "VoiceJudge",
    "VoiceJudgmentRefusedError",
    "domain_slug",
    "parse_extraction",
    "parse_ranking",
    "voice_judge_from_config",
]
