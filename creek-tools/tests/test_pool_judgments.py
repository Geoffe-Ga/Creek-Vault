"""What a judgment over several notes tells the shared pool about them (#2644).

The pool refuses a call that does not say how private its text is. The judge
behind the decisions, paradox and synchronicity reports, the voice judge and the
model that names threads and eddies never said, so on a vault whose
``classification`` stage is the pool each of them would have refused. Every test
here goes through the vault's own configuration and the real
:class:`~creek.classify.llm.providers.PoolProvider`. Only the last step, the
socket, is a recorder, so what it holds is what would have left the vault.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

import pytest

from creek.classify.llm.pool_boundary import (
    POOL_GENERATE_PATH,
    POOL_URL_ENV,
    PoolDial,
    PoolRequestScope,
    PoolResponse,
    PoolTierUndeclaredError,
    declared_pool_request,
    pool_request_scope,
)
from creek.classify.llm.providers import PoolProvider
from creek.config import CreekConfig, LLMConfig, LLMRoutingConfig
from creek.generate.liminal_judge import (
    DECISION_BATCH,
    LiminalJudgmentRefusedError,
    Passage,
    Tension,
    liminal_judge_from_config,
)
from creek.generate.ontology_glossary import OntologyTerm
from creek.generate.voice import Exemplar
from creek.generate.voice_judge import (
    MAX_EXTRACT_PASSAGES,
    VoiceJudgmentRefusedError,
    voice_judge_from_config,
)
from creek.link import cluster_names
from creek.link.cluster_names import (
    MAX_NAMING_MEMBERS,
    NamingRoute,
    cluster_namer_from_config,
)
from creek.models import Fragment, FragmentSource, PrivacyTier, SourcePlatform
from tests.generate.voice_model import FakeVoiceModel
from tests.pool_support import PINNED_MODEL, generation, identity_listing

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    from creek.classify.llm.base import LLMProvider

_REAL_CONFIGURED_ROUTE: Final = cluster_names._configured_route
"""The builder ``conftest`` swaps out, so that no test finds a real model."""

_OPEN: Final = PrivacyTier.OPEN
_UNSET: Final = PrivacyTier.UNCLASSIFIED
_PERSONAL: Final = PrivacyTier.PERSONAL
_INTIMATE: Final = PrivacyTier.INTIMATE

_POOL: Final = LLMConfig(provider="pool", model=PINNED_MODEL)
_CONFIG: Final = CreekConfig(llm=LLMRoutingConfig(default=_POOL, classification=_POOL))
"""A hosted vault: every stage is the pool, and there is no model on the device."""


class _Pool:
    """The pool's end of the wire: it records each request and answers it.

    Attributes:
        calls: The body of every request that carried text, in order.
    """

    def __init__(self) -> None:
        """Start with nothing recorded."""
        self.calls: list[Mapping[str, object]] = []
        self._model = FakeVoiceModel()

    def request(
        self,
        _dial: PoolDial,
        path: str,
        *,
        payload: Mapping[str, object] | None,
        **_: object,
    ) -> PoolResponse:
        """Answer the way the pool does, in place of :meth:`PoolDial.request`."""
        if payload is None:
            return PoolResponse(200, identity_listing())
        assert path == POOL_GENERATE_PATH
        self.calls.append(payload)
        answer = self._model.complete(str(payload["prompt"])).text
        return PoolResponse(200, generation(text=answer))

    @property
    def tiers(self) -> list[object]:
        """The level each call said its text is at."""
        return [call["tier"] for call in self.calls]


@pytest.fixture
def pool(monkeypatch: pytest.MonkeyPatch) -> _Pool:
    """A pinned pool whose socket is a recorder."""
    recorder = _Pool()
    monkeypatch.setattr(cluster_names, "_configured_route", _REAL_CONFIGURED_ROUTE)
    monkeypatch.setenv(POOL_URL_ENV, "https://pool.vendor.test")
    monkeypatch.setattr(
        PoolDial,
        "request",
        lambda dial, path, **sent: recorder.request(dial, path, **sent),
    )
    return recorder


def _note(number: int, tier: PrivacyTier) -> Fragment:
    """Note *number*; its title and words name its level."""
    return Fragment(
        id=f"frag-{number:012d}",
        title=f"{tier.value} boat {number}",
        source=FragmentSource(platform=SourcePlatform.JOURNAL),
        privacy_tier=tier,
    )


def _notes(tiers: Sequence[PrivacyTier]) -> list[tuple[Fragment, str]]:
    """One note, with its words, for each of *tiers*."""
    return [
        (_note(number, tier), f"The {tier.value} words of boat {number}.")
        for number, tier in enumerate(tiers)
    ]


def _passages(tiers: Sequence[PrivacyTier]) -> list[Passage]:
    """The notes as the report judge takes them."""
    return [Passage(fragment=note, body=body) for note, body in _notes(tiers)]


def _pairs(tiers: Sequence[PrivacyTier]) -> list[tuple[Passage, Passage]]:
    """Each note beside an open one."""
    beside = Passage(fragment=_note(99, _OPEN), body="A calm harbour.")
    return [(passage, beside) for passage in _passages(tiers)]


def _exemplars(tiers: Sequence[PrivacyTier]) -> list[Exemplar]:
    """The notes as the voice judge takes them."""
    return [Exemplar(fragment=note, body=body) for note, body in _notes(tiers)]


def _decisions(tiers: Sequence[PrivacyTier]) -> object:
    return liminal_judge_from_config(_CONFIG).decisions(_passages(tiers))


def _paradoxes(tiers: Sequence[PrivacyTier]) -> object:
    return liminal_judge_from_config(_CONFIG).contradictions(_pairs(tiers))


def _coincidences(tiers: Sequence[PrivacyTier]) -> object:
    return liminal_judge_from_config(_CONFIG).coincidences(_pairs(tiers))


def _flattened(tiers: Sequence[PrivacyTier]) -> object:
    tensions = [Tension(f"The {tier.value} pull.", frozenset({tier})) for tier in tiers]
    return liminal_judge_from_config(_CONFIG).flattened("A draft.", tensions)


def _unglossed(tiers: Sequence[PrivacyTier]) -> object:
    term = OntologyTerm(label="Eddy", category="concept", gloss_seed="a cluster")
    judge = liminal_judge_from_config(_CONFIG)
    return judge.unglossed("An intimate draft.", [term], frozenset(tiers))


def _ranking(tiers: Sequence[PrivacyTier]) -> object:
    return voice_judge_from_config(_CONFIG).rank("analytical", _exemplars(tiers), 5)


def _extraction(tiers: Sequence[PrivacyTier]) -> object:
    return voice_judge_from_config(_CONFIG).extract(_exemplars(tiers))


def _name(tiers: Sequence[PrivacyTier]) -> str | None:
    notes = _notes(tiers)
    words = {note.id: body for note, body in notes}
    namer = cluster_namer_from_config(_CONFIG).with_bodies(words.__getitem__)
    return namer.name([note for note, _body in notes], kind="eddy")


_ASKS: Final[dict[str, Callable[[Sequence[PrivacyTier]], object]]] = {
    "decisions": _decisions,
    "paradox": _paradoxes,
    "synchronicity": _coincidences,
    "paradox-in-a-draft": _flattened,
    "terms-in-a-draft": _unglossed,
    "voice-ranking": _ranking,
    "voice-extraction": _extraction,
    "cluster-name": _name,
}
"""Every question the three modules ask a model."""

_each_ask = pytest.mark.parametrize("ask", _ASKS.values(), ids=_ASKS.keys())


@_each_ask
@pytest.mark.parametrize(
    ("tiers", "said"),
    [
        ((_OPEN, _OPEN), "open"),
        ((_OPEN, _PERSONAL), "personal"),
        ((_PERSONAL, _OPEN), "personal"),
        ((_OPEN, _UNSET), "personal"),
    ],
    ids=["all-open", "one-personal", "personal-first", "one-without-a-level"],
)
def test_a_call_says_the_strictest_level_of_its_notes(
    pool: _Pool,
    ask: Callable[[Sequence[PrivacyTier]], object],
    tiers: tuple[PrivacyTier, ...],
    said: str,
) -> None:
    """The pool is asked, and told the level of the most private note it sees."""
    assert ask(tiers) is not None

    assert pool.tiers == [said]


@_each_ask
def test_an_intimate_note_is_in_no_call(
    pool: _Pool, ask: Callable[[Sequence[PrivacyTier]], object]
) -> None:
    """The others are still judged; the intimate one stays in the vault.

    A draft is one text, so one that stands on an intimate note is not sent.
    """
    if ask is _unglossed:
        with pytest.raises(LiminalJudgmentRefusedError) as refused:
            ask((_OPEN, _INTIMATE))
        assert refused.value.unavailable
        assert pool.calls == []
        return

    ask((_OPEN, _INTIMATE))

    assert pool.tiers == ["open"]
    assert "intimate" not in str(pool.calls)


@_each_ask
def test_intimate_notes_alone_send_nothing(
    pool: _Pool, ask: Callable[[Sequence[PrivacyTier]], object]
) -> None:
    """With only intimate notes and no model on the device, nothing is asked."""
    if ask is _name:
        assert ask((_INTIMATE, _INTIMATE)) is None
    else:
        with pytest.raises((LiminalJudgmentRefusedError, VoiceJudgmentRefusedError)):
            ask((_INTIMATE, _INTIMATE))

    assert pool.calls == []


@pytest.mark.parametrize(
    ("ask", "batch"),
    [(_decisions, DECISION_BATCH), (_extraction, MAX_EXTRACT_PASSAGES)],
    ids=["decisions", "voice-extraction"],
)
def test_each_batch_says_its_own_level(
    pool: _Pool, ask: Callable[[Sequence[PrivacyTier]], object], batch: int
) -> None:
    """A personal note in one call doesn't change what the next one says."""
    ask([_PERSONAL, *[_OPEN] * (batch - 1), _OPEN])

    assert pool.tiers == ["personal", "open"]


def test_a_name_says_the_level_of_the_notes_it_shows(pool: _Pool) -> None:
    """A member past the ones a naming prompt carries doesn't count."""
    assert _name([*[_OPEN] * MAX_NAMING_MEMBERS, _PERSONAL]) == "Fake Name"

    assert pool.tiers == ["open"]


def test_a_level_nobody_can_read_is_not_sent(pool: _Pool) -> None:
    """The pool has no word for it, so the provider refuses before a dial."""
    route = NamingRoute(provider=PoolProvider(_POOL), provider_name="pool")
    unread = _note(1, _OPEN).model_copy(update={"privacy_tier": "secret"})

    assert not route.admits(unread)
    for tiers in ([], [unread.privacy_tier, _OPEN], [_INTIMATE, _OPEN]):
        with route.saying(tiers), pytest.raises(PoolTierUndeclaredError):
            route.provider.complete("Any words.")
    assert pool.calls == []


def _refused(provider: LLMProvider) -> None:
    """Assert a call that says nothing of its text is refused."""
    with pytest.raises(PoolTierUndeclaredError):
        provider.complete("Any words.")


def test_a_judgment_leaves_the_requests_own_level_as_it_was(pool: _Pool) -> None:
    """One request can hold a judgment and a draft of more private notes.

    They share a scope, and a judgment over open notes used to leave ``open``
    on it for whatever was sent next.
    """
    scope = PoolRequestScope()
    provider = PoolProvider(_POOL)
    with pool_request_scope(scope):
        _decisions((_OPEN,))
        assert scope.tier is None
        _refused(provider)
        with declared_pool_request(_PERSONAL):
            _decisions((_OPEN,))
            provider.complete("The draft.")

    assert pool.tiers == ["open", "open", "personal"]
