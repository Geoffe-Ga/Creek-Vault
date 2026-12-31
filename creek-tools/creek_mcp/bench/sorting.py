"""``bench sorting``: which model sorts the owner's posts the way the owner does.

Creek asks a model where a piece of writing sits in the cycle (its phase) and
whether the stance is medicine or toxic (its dosage). Nobody but the writer can say
whether an answer is right. So this takes the writer's own answers for some of
their **published** posts, asks up to three sorters the same question about the same
words, and counts how often each agrees:

- a model on this computer, through Creek's own classifier and Ollama;
- Claude, through the same classifier and prompt;
- Jev, TypeSafe's hosted classifier. It writes no text: it takes the words and
  the possible answers, and says which one fits.

**What may be sent.** Only a whole Substack post that its export marks published
and open to everyone, and that the vault does not hold as ``intimate``. A draft, a
post for paying readers, a private note and a part of a cut note never get this far.
Labels that match no such post are counted and left out.

**Nothing leaves without two yeses.** With a cloud sorter named, the command prints
what it would send, to whom, and the most it can cost, and stops. It sends
only with ``--send-published-posts``, and then only when Creek's own cloud consent
(:func:`~creek.classify.llm.consent.has_cloud_consent`) and each key are there.
All of that is checked before the first request.

**What it writes.** The table it prints holds counts. ``--out`` also names each post,
with the owner's answer and each sorter's, and never the post's words. The file can
be read by its owner only and is never overwritten.
"""

from __future__ import annotations

import json
import os
import re
import time
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Final, Protocol

import httpx

from creek.classify.calibration import CalibrationEntry, _extract_label, _fragment_for
from creek.classify.llm import LLMClassifier
from creek.classify.llm.consent import CLOUD_CONSENT_ENV, has_cloud_consent
from creek.classify.llm.prompts import (
    WAVELENGTH_BLOCK,
    _sanitise_for_prompt,
    build_classification_prompt,
)
from creek.classify.llm.providers import build_provider
from creek.classify.privacy_filter import raw_privacy_tier
from creek.config import LLMConfig
from creek.models import Dosage, Phase, PrivacyTier, SourcePlatform
from creek.vault.reader import iter_vault_fragments
from creek_mcp.bench.eval.review import write_private
from creek_mcp.bench.local_only import refuse_cloud_tag
from creek_mcp.tools.handshake import vault_available

if TYPE_CHECKING:
    import argparse
    from collections.abc import Callable, Iterable, Mapping, Sequence

    from creek.classify.llm import LLMClassificationResult
    from creek.classify.llm.base import LLMProvider
    from creek.classify.llm.completion import Completion
    from creek.models import Fragment

DIMENSIONS: Final[tuple[str, ...]] = ("phase", "dosage")
"""What is compared: the two answers the owner gives for a post."""

OPEN: Final[str] = "unclassified"
"""The answer that says the writing doesn't show it. The owner may give it too."""

CLAUDE_PRICES: Final[dict[str, tuple[float, float]]] = {
    "claude-sonnet-5-6": (2.0, 10.0),
    "claude-sonnet-4-6": (3.0, 15.0),
}
"""USD per million tokens read and written, from Anthropic's list, 2026-12-31."""

CLAUDE_MAX_TOKENS: Final[int] = 4096
"""Room for an answer. A model that thinks first spends some of it on that, and
the 1,024 Creek asks for by default would cut the answer off."""

JEV_MODEL: Final[str] = "jev-1.16.0"
"""Pinned, because the vendor's ``jev-latest`` moves."""

JEV_URL: Final[str] = "https://api.typesafe.ai/v1/systemone"
JEV_KEY_ENV: Final[str] = "TYPESAFE_API_KEY"
JEV_PRICE: Final[float] = 0.042
"""USD per million tokens read, from TypeSafe's list. Its answers cost nothing."""

ANTHROPIC_KEY_ENV: Final[str] = "ANTHROPIC_API_KEY"

_FRAGMENTS_ROOT: Final[str] = "01-Fragments"
_BYTES_PER_TOKEN: Final[int] = 3
_MILLION: Final[int] = 1_000_000
_JEV_TIMEOUT: Final[float] = 60.0
_TOO_MANY_REQUESTS: Final[int] = 429
_LEAST_SHOWN: Final[float] = 0.01
_MEANING: Final[re.Pattern[str]] = re.compile(
    r"^   - (\w+): (.+(?:\n     .+)*)", re.MULTILINE
)
_ALLOWED: Final[dict[str, frozenset[str]]] = {
    "phase": frozenset(Phase),
    "dosage": frozenset(Dosage),
}
_ASKED: Final[dict[str, str]] = {
    "phase": (
        "Where is the writer's energy in the cycle as they write this? Not how "
        "finished, confident or good the writing is: writing well about a subject "
        "is not peaking."
    ),
    "dosage": (
        "Is the stance the writer takes toward experience the right size for them? "
        "A calm or useful tone is not enough for medicine: look at what the stance "
        "does."
    ),
}
_NOT_SHOWN: Final[str] = (
    "the text teaches, reports or argues and does not tell how the writer "
    "themselves is now"
)

_NOT_A_VAULT: Final[str] = "--vault does not name a Creek vault"
_BAD_LABELS: Final[str] = (
    "--labels must be a JSON list of posts, each with a title, a phase and a dosage "
    "that Creek knows, and no title twice"
)
_NO_POSTS: Final[str] = "no label matches a published post in this vault"
_TWO_POSTS: Final[str] = "two published posts in this vault share a labelled title"
_NO_SORTER: Final[str] = "name at least one of --local, --claude and --jev"
_NO_PRICE: Final[str] = (
    "--claude must be one of the models this command has a price for"
)
_NO_CONSENT: Final[str] = f"--send-published-posts also needs {CLOUD_CONSENT_ENV}"
_NO_KEY: Final[str] = "the variable {} is not set"
_NOT_SERVED: Final[str] = "Ollama on this computer does not serve the --local model"
_OUT_EXISTS: Final[str] = "--out already exists"


@dataclass(frozen=True, slots=True)
class Labelled:
    """One published post and what its writer says it is.

    Attributes:
        title: The post's title.
        body: Its words, as the vault holds them.
        phase: The writer's own phase, or :data:`OPEN` for none.
        dosage: The writer's own dosage, or :data:`OPEN` for none.
    """

    title: str
    body: str
    phase: str
    dosage: str


@dataclass(frozen=True, slots=True)
class Answer:
    """What one sorter said about one post.

    Attributes:
        phase: Its phase, or :data:`OPEN`.
        dosage: Its dosage, or :data:`OPEN`.
        answered: ``False`` when no usable answer came, which is not the same as
            leaving it open.
    """

    phase: str = OPEN
    dosage: str = OPEN
    answered: bool = True


@dataclass(slots=True)
class Spent:
    """Tokens a cloud sorter has reported so far."""

    read: int = 0
    written: int = 0


class Sorter(Protocol):
    """One way to sort a post."""

    name: str
    """What the report calls it."""

    leaves_device: bool
    """Whether the post is sent to someone else's computer."""

    @property
    def ready(self) -> bool:
        """Whether it can be asked at all."""

    def most_it_can_cost(self, posts: Iterable[Labelled]) -> float:
        """Return an upper bound in USD for sorting *posts*."""

    def cost(self) -> float:
        """Return what the answers so far cost in USD, as the vendor counted them."""

    def sort(self, post: Labelled) -> Answer:
        """Return this sorter's answer for *post*."""


# ---- The posts ----


def load_labels(path: Path) -> dict[str, tuple[str, str]]:
    """Read the writer's own answers.

    Args:
        path: A JSON list of ``{"title", "phase", "dosage"}``.

    Returns:
        ``{title: (phase, dosage)}``, the title as :func:`_plain` has it.

    Raises:
        ValueError: When the file is anything else.
    """
    try:
        rows = json.loads(path.read_text(encoding="utf-8"))
    except ValueError:
        raise ValueError(_BAD_LABELS) from None
    if not isinstance(rows, list) or not rows or not all(map(_is_label, rows)):
        raise ValueError(_BAD_LABELS)
    labels = {_plain(row["title"]): (row["phase"], row["dosage"]) for row in rows}
    if len(labels) != len(rows):
        raise ValueError(_BAD_LABELS)
    return labels


def _is_label(row: object) -> bool:
    """Say whether *row* is one post's title, phase and dosage."""
    if not isinstance(row, dict) or not isinstance(row.get("title"), str):
        return False
    return all(row.get(name) in _ALLOWED[name] for name in DIMENSIONS)


def _plain(title: str) -> str:
    """Return *title* without the differences a copy of it can pick up."""
    curly = str.maketrans({"\u2019": "'", "\u2018": "'", "\u201c": '"', "\u201d": '"'})
    return " ".join(title.translate(curly).split()).casefold()


def labelled_posts(
    vault: Path, labels: Mapping[str, tuple[str, str]]
) -> list[Labelled]:
    """Return the published posts in *vault* that the writer labelled.

    Args:
        vault: A Creek vault.
        labels: :func:`load_labels`' answer.

    Returns:
        The posts, in the vault's order.

    Raises:
        ValueError: When none matches, or two posts share a labelled title.
    """
    if not vault_available(vault):
        raise ValueError(_NOT_A_VAULT)
    posts: dict[str, Labelled] = {}
    for _path, fragment, body, raw in iter_vault_fragments(vault / _FRAGMENTS_ROOT):
        title = _plain(fragment.title)
        if title not in labels or not _is_public_post(fragment, raw):
            continue
        if title in posts:
            raise ValueError(_TWO_POSTS)
        posts[title] = Labelled(fragment.title, body, *labels[title])
    if not posts:
        raise ValueError(_NO_POSTS)
    return list(posts.values())


def _is_public_post(fragment: Fragment, raw: Mapping[str, object]) -> bool:
    """Say whether anyone can already read this note's words on the web."""
    return (
        fragment.source.platform == SourcePlatform.SUBSTACK
        and fragment.parent_id is None
        and raw.get("published") is True
        and raw.get("substack_audience") == "everyone"
        and raw_privacy_tier(raw) is not PrivacyTier.INTIMATE
    )


# ---- The sorters ----


class _AsksOnce(LLMClassifier):
    """Creek's classifier, without a second paid try at an unreadable answer."""

    MAX_RETRIES: int = 1


class _Metered:
    """A provider with room for a longer answer, which keeps count of tokens."""

    def __init__(self, provider: LLMProvider, spent: Spent) -> None:
        """Wrap *provider* and add what it reports to *spent*."""
        self._provider = provider
        self._spent = spent
        self.is_cloud = provider.is_cloud

    @property
    def model(self) -> str:
        """The model the provider answers with."""
        return self._provider.model

    @property
    def available(self) -> bool:
        """Whether the provider can be asked."""
        return self._provider.available

    def complete(
        self, prompt: str, *, max_tokens: int | None = None, system: str | None = None
    ) -> Completion:
        """Ask the provider, with :data:`CLAUDE_MAX_TOKENS` unless told otherwise."""
        completion = self._provider.complete(
            prompt, max_tokens=max_tokens or CLAUDE_MAX_TOKENS, system=system
        )
        usage = getattr(completion, "usage", None) or {}
        self._spent.read += usage.get("input_tokens", 0)
        self._spent.written += usage.get("output_tokens", 0)
        return completion


def _entry(post: Labelled) -> CalibrationEntry:
    """Return *post* as the calibration has it.

    Every post gets the same id, so that each prompt shows the same examples.
    """
    return CalibrationEntry(id="post", title=post.title, body=post.body, expected={})


def _answer(result: LLMClassificationResult) -> Answer:
    """Read phase and dosage off Creek's own verdict."""
    return Answer(
        phase=_extract_label(result.fragment, "phase") or OPEN,
        dosage=_extract_label(result.fragment, "dosage") or OPEN,
        answered=result.succeeded,
    )


class LocalSorter:
    """Creek's classifier with a model on this computer."""

    leaves_device = False

    @property
    def ready(self) -> bool:
        """Whether Ollama here serves the model."""
        return self._classifier.available

    def __init__(self, model: str) -> None:
        """Prepare *model*, served by Ollama here."""
        self.name = model
        self._classifier = LLMClassifier(LLMConfig(provider="ollama", model=model))

    def most_it_can_cost(self, posts: Iterable[Labelled]) -> float:
        """Return nothing: the model runs here."""
        del posts
        return 0.0

    def cost(self) -> float:
        """Return nothing: the model runs here."""
        return 0.0

    def sort(self, post: Labelled) -> Answer:
        """Sort *post* as ``creek classify`` would."""
        entry = _entry(post)
        result = self._classifier.classify_with_reasoning(
            _fragment_for(entry), content=entry.body
        )
        return _answer(result)


class ClaudeSorter:
    """Creek's classifier and prompt, with Claude."""

    leaves_device = True
    ready = True

    def __init__(
        self,
        model: str,
        provider_factory: Callable[[LLMConfig], LLMProvider] = build_provider,
    ) -> None:
        """Prepare *model*. No provider is built until the first post."""
        self.name = model
        self._price = CLAUDE_PRICES[model]
        self._config = LLMConfig(provider="anthropic", model=model)
        self._factory = provider_factory
        self._spent = Spent()
        self._classifier: LLMClassifier | None = None

    def most_it_can_cost(self, posts: Iterable[Labelled]) -> float:
        """Return the price of every prompt and of an answer that fills its room."""
        read, written = self._price
        return (
            sum(
                read * _tokens(self._prompt(post)) + written * CLAUDE_MAX_TOKENS
                for post in posts
            )
            / _MILLION
        )

    def _prompt(self, post: Labelled) -> str:
        """Return the prompt Creek writes for *post*."""
        entry = _entry(post)
        return build_classification_prompt(
            self._config, _fragment_for(entry), entry.body
        )

    def cost(self) -> float:
        """Return the price of the tokens Anthropic reported."""
        read, written = self._price
        return (read * self._spent.read + written * self._spent.written) / _MILLION

    def sort(self, post: Labelled) -> Answer:
        """Sort *post* with one call."""
        if self._classifier is None:
            provider = _Metered(self._factory(self._config), self._spent)
            self._classifier = _AsksOnce(self._config, provider=provider)
        entry = _entry(post)
        result = self._classifier.classify_with_reasoning(
            _fragment_for(entry), content=entry.body
        )
        return _answer(result)


class JevSorter:
    """TypeSafe's hosted classifier, asked with Creek's own words for each answer."""

    leaves_device = True
    ready = True
    name = JEV_MODEL

    def __init__(self, key: str = "", client: httpx.Client | None = None) -> None:
        """Prepare a client that sends *key*, or use the one given."""
        self._key = key
        self._client = client or httpx.Client(timeout=_JEV_TIMEOUT)
        self._read = 0

    def most_it_can_cost(self, posts: Iterable[Labelled]) -> float:
        """Return the price of every request."""
        sizes = (_tokens(json.dumps(jev_request(post))) for post in posts)
        return JEV_PRICE * sum(sizes) / _MILLION

    def cost(self) -> float:
        """Return the price of the tokens TypeSafe reported."""
        return JEV_PRICE * self._read / _MILLION

    def sort(self, post: Labelled) -> Answer:
        """Sort *post* with one request.

        Raises:
            httpx.HTTPStatusError: When TypeSafe refuses the key, the account or
                the shape of the request. It would refuse every other post too.
        """
        try:
            response = self._client.post(
                JEV_URL,
                json=jev_request(post),
                headers={"Authorization": f"Bearer {self._key}"},
            )
        except httpx.HTTPError:
            return Answer(answered=False)
        if response.is_client_error and response.status_code != _TOO_MANY_REQUESTS:
            response.raise_for_status()
        return self._read_reply(response)

    def _read_reply(self, response: httpx.Response) -> Answer:
        """Return the answer in *response*, and count what it cost."""
        try:
            response.raise_for_status()
            reply = response.json()
            phase, dosage = (reply["answers"][name]["choice"] for name in DIMENSIONS)
            self._read += int(reply["usage"]["input_tokens"])
        except (httpx.HTTPStatusError, ValueError, KeyError, TypeError):
            return Answer(answered=False)
        if phase not in _ALLOWED["phase"] or dosage not in _ALLOWED["dosage"]:
            return Answer(answered=False)
        return Answer(phase=phase, dosage=dosage)


def meanings(dimension: str) -> dict[str, str]:
    """Return what each answer means, in the words Creek's own prompt uses.

    Args:
        dimension: ``phase`` or ``dosage``.

    Returns:
        ``{answer: meaning}``, with :data:`OPEN` last.
    """
    found = {
        word: " ".join(meaning.split())
        for word, meaning in _MEANING.findall(WAVELENGTH_BLOCK)
        if word in _ALLOWED[dimension]
    }
    return found | {OPEN: _NOT_SHOWN}


def jev_request(post: Labelled) -> dict[str, object]:
    """Return the request that sorts *post*: the same words Creek's prompt holds."""
    words = f"{_sanitise_for_prompt(post.title)}\n\n{_sanitise_for_prompt(post.body)}"
    return {
        "model": JEV_MODEL,
        "state": words,
        "questions": {
            name: {
                "type": "choice",
                "instructions": _ASKED[name],
                "criteria": meanings(name),
            }
            for name in DIMENSIONS
        },
    }


def _tokens(text: str) -> int:
    """Return more tokens than *text* is likely to be."""
    return len(text.encode()) // _BYTES_PER_TOKEN + 1


# ---- The comparison ----


@dataclass(frozen=True, slots=True)
class Compared:
    """One sorter's answers beside the writer's.

    Attributes:
        name: The sorter.
        answers: One for each post, in the posts' order.
        seconds: How long all of them took.
        cost: What they cost in USD.
    """

    name: str
    answers: tuple[Answer, ...]
    seconds: float
    cost: float


def compare(posts: Sequence[Labelled], sorters: Iterable[Sorter]) -> list[Compared]:
    """Ask every sorter about every post."""
    compared = []
    for sorter in sorters:
        started = time.monotonic()
        answers = tuple(map(sorter.sort, posts))
        seconds = time.monotonic() - started
        compared.append(Compared(sorter.name, answers, seconds, sorter.cost()))
    return compared


def _tally(
    posts: Sequence[Labelled], answers: Sequence[Answer], name: str
) -> tuple[int, int, int]:
    """Count answers that agree with the writer, that differ, and that are left open.

    Leaving a post open agrees with a writer who says it shows nothing, and an
    answer that never came agrees with nobody.
    """
    right = wrong = left_open = 0
    for post, answer in zip(posts, answers, strict=True):
        said = getattr(answer, name)
        if not answer.answered:
            continue
        if said == getattr(post, name):
            right += 1
        elif said == OPEN:
            left_open += 1
        else:
            wrong += 1
    return right, wrong, left_open


def render(posts: Sequence[Labelled], compared: Iterable[Compared]) -> str:
    """Return the table the command prints. It holds counts, and no title."""
    lines = [f"{len(posts)} published posts, against the writer's own answers", ""]
    for name in DIMENSIONS:
        same = Counter(getattr(post, name) for post in posts).most_common(1)[0][1]
        lines += [name, f"  {'':<20}{'right':>6}{'wrong':>6}{'open':>6}{'none':>6}"]
        for each in compared:
            right, wrong, left_open = _tally(posts, each.answers, name)
            none = len(posts) - right - wrong - left_open
            lines.append(
                f"  {each.name:<20}{right:>6}{wrong:>6}{left_open:>6}{none:>6}"
            )
        lines += [f"  {'one answer for all':<20}{same:>6}{len(posts) - same:>6}", ""]
    lines += [f"  {each.name}: {_effort(each)}" for each in compared]
    return "\n".join(lines)


def _effort(each: Compared) -> str:
    """Say what a sorter took."""
    return f"{each.seconds:.0f} s, ${each.cost:.4f}"


def _record(posts: Sequence[Labelled], compared: Iterable[Compared]) -> str:
    """Return the private file: every post's title, and each answer for it."""
    done = list(compared)
    rows = [
        {
            "title": post.title,
            "yours": {name: getattr(post, name) for name in DIMENSIONS},
        }
        | {
            each.name: {name: getattr(each.answers[index], name) for name in DIMENSIONS}
            | {"answered": each.answers[index].answered}
            for each in done
        }
        for index, post in enumerate(posts)
    ]
    return json.dumps(rows, indent=2, ensure_ascii=False) + "\n"


# ---- The command ----


def add_sorting_arguments(parser: argparse.ArgumentParser) -> None:
    """Register the ``sorting`` subcommand's flags on *parser*."""
    parser.add_argument("--vault", type=Path, required=True)
    parser.add_argument(
        "--labels", type=Path, required=True, help="JSON: your own phase and dosage"
    )
    parser.add_argument("--local", default=None, help="an Ollama model, as qwen3:8b")
    parser.add_argument("--claude", default=None, help="a Claude model")
    parser.add_argument("--jev", action="store_true", help=f"TypeSafe's {JEV_MODEL}")
    parser.add_argument(
        "--send-published-posts",
        action="store_true",
        help="send the posts to the cloud sorters named, which costs money",
    )
    parser.add_argument("--out", type=Path, required=True)


def run_sorting_command(
    args: argparse.Namespace,
    *,
    environ: Mapping[str, str] | None = None,
    sorters: Callable[[argparse.Namespace, Mapping[str, str]], list[Sorter]]
    | None = None,
) -> str:
    """Run ``bench sorting`` from parsed flags.

    Args:
        args: Flags registered by :func:`add_sorting_arguments`.
        environ: Where keys are looked for; the process's own by default.
        sorters: Builds the sorters; injected so tests never dial.

    Returns:
        The plan, or the table and where the answers are.

    Raises:
        ValueError: For every refusal, before anything is sent.
    """
    env = os.environ if environ is None else environ
    _refuse_bad_flags(args)
    labels = load_labels(args.labels)
    posts = labelled_posts(args.vault, labels)
    chosen = (sorters or _sorters)(args, env)
    left_out = len(labels) - len(posts)
    note = f"{left_out} labelled titles match no published post and are left out."
    abroad = [sorter for sorter in chosen if sorter.leaves_device]
    if abroad and not args.send_published_posts:
        return f"{_plan(posts, abroad)}\n{note}"
    if abroad:
        _require_credentials(args, env)
    if not all(sorter.ready for sorter in chosen):
        raise ValueError(_NOT_SERVED)
    compared = compare(posts, chosen)
    write_private(args.out, _record(posts, compared))
    return f"{render(posts, compared)}\n\n{note}\nEvery answer: {args.out}"


def _refuse_bad_flags(args: argparse.Namespace) -> None:
    """Refuse flags that cannot make a run.

    Raises:
        ValueError: When no sorter is named, a local model is one that Ollama
            answers from its cloud, a Claude model has no price here, or the
            answers' file exists.
    """
    if not (args.local or args.claude or args.jev):
        raise ValueError(_NO_SORTER)
    if args.local:
        refuse_cloud_tag(args.local)
    if args.claude and args.claude not in CLAUDE_PRICES:
        raise ValueError(_NO_PRICE)
    if args.out.exists():
        raise ValueError(_OUT_EXISTS)


def _require_credentials(args: argparse.Namespace, env: Mapping[str, str]) -> None:
    """Refuse a cloud run without Creek's cloud consent and each vendor's key.

    Raises:
        ValueError: Naming what is missing, never a value.
    """
    if not has_cloud_consent():
        raise ValueError(_NO_CONSENT)
    needed = [(args.claude, ANTHROPIC_KEY_ENV), (args.jev, JEV_KEY_ENV)]
    for asked, name in needed:
        if asked and not env.get(name, "").strip():
            raise ValueError(_NO_KEY.format(name))


def _sorters(args: argparse.Namespace, env: Mapping[str, str]) -> list[Sorter]:
    """Build the sorters *args* names. None of them dials yet."""
    chosen: list[Sorter] = []
    if args.local:
        chosen.append(LocalSorter(args.local))
    if args.jev:
        chosen.append(JevSorter(env.get(JEV_KEY_ENV, "").strip()))
    if args.claude:
        chosen.append(ClaudeSorter(args.claude))
    return chosen


def _plan(posts: Sequence[Labelled], abroad: Iterable[Sorter]) -> str:
    """Say what a run would send, and the most it can cost."""
    lines = ["Nothing was sent. With --send-published-posts this would send:"]
    lines += [
        f"  {len(posts)} published posts to {sorter.name}, "
        f"for at most ${max(sorter.most_it_can_cost(posts), _LEAST_SHOWN):.2f}"
        for sorter in abroad
    ]
    return "\n".join(lines)
