"""One fail-closed reading of a file's privacy tier (#2291, #1752, #1742, #1743).

A validated ``Fragment`` holds a real tier (``tests/test_tier_members.py``), but
an unknown one can still reach it without validation (``model_construct``,
``model_copy(update=...)``). Every reader here must still answer with a
:class:`PrivacyTier` member, and must treat a tier nobody recognises as
``intimate``. A note with no tier at all is ``personal``; a page that is not a
note has no such default, so it stays ``intimate``.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from creek.classify.privacy_filter import fragment_tier, raw_privacy_tier
from creek.classify.privacy_pass import assign_tier, needs_tier
from creek.compile.engine import _fragment_excerpt_for_prompt
from creek.generate.voice import _eligible_register
from creek.models import (
    Authorship,
    CompiledPage,
    Confidence,
    Fragment,
    FragmentSource,
    PrivacyTier,
    SourcePlatform,
    VoiceClassification,
    VoiceRegister,
)
from creek.vault.index import _declared_tier
from creek.vault.tier_reading import (
    DEFAULT_TIER,
    UNREADABLE_TIER,
    declares_tier,
    parse_tier,
)
from creek_mcp.tier_ceiling import TierCeiling, frontmatter_tier, routing_tier

_BODY = "a synthetic body no prompt should carry"

_UNDECLARED: dict[str, dict[str, object]] = {
    "absent": {},
    "null": {"privacy_tier": None},
    "empty": {"privacy_tier": ""},
}
"""Three ways a header can name no tier."""


def _fragment(tier: PrivacyTier = PrivacyTier.OPEN) -> Fragment:
    """Build a voice-eligible fragment at *tier*."""
    return Fragment(
        id="frag-tier-2291",
        title="Synthetic title",
        privacy_tier=tier,
        source=FragmentSource(platform=SourcePlatform.JOURNAL, author=Authorship.SELF),
        voice=VoiceClassification(
            voice_register=VoiceRegister.ANALYTICAL, confidence=Confidence.SETTLED
        ),
    )


def _unvalidated(tier: str) -> Fragment:
    """Return a fragment holding *tier* past validation, as ``model_copy`` allows."""
    return _fragment().model_copy(update={"privacy_tier": tier})


@pytest.mark.parametrize("raw", _UNDECLARED.values(), ids=_UNDECLARED.keys())
def test_every_reader_answers_an_unmarked_note_with_the_one_default(
    raw: dict[str, object],
) -> None:
    """Fragment, raw-header, MCP and index readers share one default."""
    fragment = _fragment()
    note = raw | {"type": "fragment"}

    assert not declares_tier(note)
    assert fragment_tier(fragment, note) is DEFAULT_TIER
    assert raw_privacy_tier(note) is DEFAULT_TIER
    assert frontmatter_tier(note) is DEFAULT_TIER
    assert _declared_tier(fragment, note) == DEFAULT_TIER.value
    assert DEFAULT_TIER is PrivacyTier.PERSONAL


@pytest.mark.parametrize("raw", _UNDECLARED.values(), ids=_UNDECLARED.keys())
@pytest.mark.parametrize("kind", [None, "thread", "eddy"])
def test_an_unmarked_page_that_is_not_a_note_stays_intimate(
    raw: dict[str, object], kind: str | None
) -> None:
    """A page Creek compiled may quote an intimate note, so it gets no default."""
    page = raw | {"type": kind}

    assert raw_privacy_tier(page) is UNREADABLE_TIER
    assert frontmatter_tier(page) is UNREADABLE_TIER
    assert UNREADABLE_TIER is PrivacyTier.INTIMATE


@pytest.mark.parametrize("raw", _UNDECLARED.values(), ids=_UNDECLARED.keys())
def test_a_note_with_an_empty_tier_loads_as_one_with_none(
    raw: dict[str, object],
) -> None:
    """``privacy_tier:`` with nothing after it used to make the note unreadable."""
    header = _fragment().model_dump(mode="json", exclude={"privacy_tier"}) | raw

    note = Fragment.model_validate(header)

    assert note.privacy_tier is PrivacyTier.UNCLASSIFIED
    assert needs_tier(header)
    assert assign_tier(note, header).privacy_tier is DEFAULT_TIER


@pytest.mark.parametrize("raw", _UNDECLARED.values(), ids=_UNDECLARED.keys())
def test_a_compiled_page_with_an_empty_tier_is_intimate(
    raw: dict[str, object],
) -> None:
    """A page may quote an intimate note, so a level it lacks is the strictest."""
    page = CompiledPage.model_validate(
        {
            "target_kind": "thread",
            "target_id": "thread-2643",
            "title": "Boats",
        }
        | raw
    )

    assert page.privacy_tier is PrivacyTier.INTIMATE


@pytest.mark.parametrize("value", ["  ", "super-secret", []])
def test_a_tier_nobody_can_read_is_not_an_empty_one(value: object) -> None:
    """A mark with a typo in it may have meant ``intimate``, so it isn't dropped."""
    header = _fragment().model_dump(mode="json") | {"privacy_tier": value}

    assert not needs_tier(header)
    with pytest.raises(ValidationError):
        Fragment.model_validate(header)


@pytest.mark.parametrize("value", ["super-secret", ["open"], {"tier": "open"}, 3])
def test_an_unrecognised_tier_fails_closed(value: object) -> None:
    """A value outside the vocabulary, of any YAML type, reads as ``intimate``."""
    raw = {"type": "fragment", "privacy_tier": value}

    assert declares_tier(raw)
    assert parse_tier(value) is None
    assert raw_privacy_tier(raw) is UNREADABLE_TIER
    assert frontmatter_tier(raw) is UNREADABLE_TIER


@pytest.mark.parametrize("tier", list(PrivacyTier))
def test_fragment_tier_answers_an_enum_member(tier: PrivacyTier) -> None:
    """An identity comparison against its answer is safe (#1752)."""
    answer = fragment_tier(_fragment(tier), {"privacy_tier": tier.value})

    assert type(answer) is PrivacyTier
    assert answer is tier


def test_fragment_tier_fails_closed_on_an_unvalidated_value() -> None:
    """A tier that skipped validation reads as ``intimate``, not as itself."""
    raw = {"privacy_tier": "super-secret"}

    assert fragment_tier(_unvalidated("super-secret"), raw) is PrivacyTier.INTIMATE


def test_a_bare_string_unclassified_is_routed_as_personal() -> None:
    """``routing_tier`` never answers ``unclassified``, whatever type came in."""
    bare = Fragment.model_construct(privacy_tier="unclassified").privacy_tier
    assert type(bare) is str

    assert routing_tier(TierCeiling.OPEN, bare) is PrivacyTier.PERSONAL


@pytest.mark.parametrize(
    ("tier", "marker"),
    [("super-secret", "Intimate"), ("intimate", "Intimate"), ("personal", "Personal")],
)
def test_the_compile_prompt_summarises_a_tier_it_cannot_vouch_for(
    tier: str, marker: str
) -> None:
    """An unrecognised tier contributes its title only, as ``intimate`` does (#1742)."""
    excerpt = _fragment_excerpt_for_prompt(
        _unvalidated(tier), _BODY, own_computer=False
    )

    assert _BODY not in excerpt
    assert excerpt.startswith(f"[{marker}-tier summary: ")


def test_the_compile_prompt_still_carries_an_open_body() -> None:
    """The guard is not a blanket refusal."""
    excerpt = _fragment_excerpt_for_prompt(_fragment(), _BODY, own_computer=False)
    assert excerpt == _BODY


def test_the_voice_corpus_refuses_a_tier_it_does_not_recognise() -> None:
    """Without the opt-in, an unrecognised tier is kept out as ``intimate`` (#1743)."""
    fragment = _unvalidated("super-secret")

    assert _eligible_register(_fragment(), allow_intimate=False) == "analytical"
    assert _eligible_register(fragment, allow_intimate=False) is None
    assert _eligible_register(fragment, allow_intimate=True) == "analytical"
