"""A field typed as a privacy tier holds a real tier, on every model (#1792).

``use_enum_values=True`` makes Pydantic keep the plain string behind an enum
member while the annotation still promises the member, so mypy approves
``fragment.privacy_tier is PrivacyTier.INTIMATE`` and it is ``False`` for an
intimate fragment. These tests hold the models to their annotation instead of
holding every reader to a convention. They ask the values, not the source, so a
new model or a new way to read a tier is covered without a pattern to update.
"""

from __future__ import annotations

import importlib
import pkgutil
from typing import TYPE_CHECKING, Any, get_args

import pytest
from pydantic import BaseModel

import creek
import creek_mcp
from creek.classify.llm.router import gated_as_intimate
from creek.classify.privacy_filter import tier_of
from creek.clean.context import _enforce_constraints
from creek.models import (
    Authorship,
    CompiledPage,
    Fragment,
    FragmentSource,
    PrivacyTier,
    SourcePlatform,
)
from creek.vault.reader import at_tier

if TYPE_CHECKING:
    from collections.abc import Iterator

_KNOWN_TIER_FIELDS = {
    ("AuthorManifest", "default_privacy_tier"),
    ("CompiledPage", "privacy_tier"),
    ("Fragment", "privacy_tier"),
    ("MediumContract", "default_privacy_tier"),
}
"""The fields the sweep must find, so an empty sweep can't pass."""


def _names_a_tier(annotation: object) -> bool:
    """Report whether *annotation* is, or contains, :class:`PrivacyTier`."""
    return annotation is PrivacyTier or any(map(_names_a_tier, get_args(annotation)))


def _models_below(model: type[BaseModel]) -> Iterator[type[BaseModel]]:
    """Yield every subclass of *model*, at any depth."""
    for child in model.__subclasses__():
        yield child
        yield from _models_below(child)


def _tier_fields() -> list[tuple[type[BaseModel], str]]:
    """Return each first-party model field whose type names a privacy tier."""
    for package in (creek, creek_mcp):
        for module in pkgutil.walk_packages(package.__path__, f"{package.__name__}."):
            if not module.name.endswith("__main__"):
                importlib.import_module(module.name)
    return [
        (model, name)
        for model in sorted(set(_models_below(BaseModel)), key=lambda m: m.__name__)
        if model.__module__.partition(".")[0] in {"creek", "creek_mcp"}
        for name, field in model.model_fields.items()
        if _names_a_tier(field.annotation)
    ]


def _fragment(
    tier: PrivacyTier | str = PrivacyTier.OPEN,
    author: Authorship = Authorship.SELF,
) -> Fragment:
    """Validate a fragment whose front matter says *tier*."""
    return Fragment.model_validate(
        {
            "id": "frag-tier-1792",
            "title": "Synthetic title",
            "privacy_tier": tier,
            "source": FragmentSource(platform=SourcePlatform.JOURNAL, author=author),
        }
    )


def _page(tier: PrivacyTier | str = PrivacyTier.OPEN) -> CompiledPage:
    """Validate a compiled page whose front matter says *tier*."""
    return CompiledPage.model_validate(
        {
            "target_kind": "thread",
            "target_id": "thread-made-up",
            "title": "Synthetic page",
            "privacy_tier": tier,
        }
    )


def test_every_tier_field_validates_to_a_member() -> None:
    """A tier read off any validated model can be compared by identity."""
    fields = _tier_fields()
    assert {(model.__name__, name) for model, name in fields} >= _KNOWN_TIER_FIELDS

    for model, name in fields:
        for tier in PrivacyTier:
            holder = model.model_construct()
            model.__pydantic_validator__.validate_assignment(holder, name, tier.value)
            held = getattr(holder, name)
            assert held is tier, f"{model.__name__}.{name} holds {type(held).__name__}"


def test_every_tier_field_copies_to_a_member() -> None:
    """``model_copy`` skips validation, so it has to keep the promise itself."""
    for model, name in _tier_fields():
        for tier in PrivacyTier:
            copied = model.model_construct().model_copy(update={name: tier.value})
            assert getattr(copied, name) is tier, f"{model.__name__}.{name}"


def test_a_copy_never_turns_an_unknown_tier_into_a_known_one() -> None:
    """The unknown value stays, so each reader still fails closed its own way."""
    copied = _fragment().model_copy(update={"privacy_tier": "retired-tier"})

    assert copied.privacy_tier == "retired-tier"
    assert tier_of(copied) is PrivacyTier.INTIMATE
    assert gated_as_intimate(copied.privacy_tier)


def test_a_copy_leaves_its_update_and_other_fields_alone() -> None:
    """Only the tier is touched, and never in the caller's own mapping."""
    update: dict[str, Any] = {"title": "New title", "privacy_tier": "intimate"}

    copied = _fragment().model_copy(update=update)

    assert copied.title == "New title"
    assert type(update["privacy_tier"]) is str
    assert _fragment().model_copy(deep=True).privacy_tier is PrivacyTier.OPEN


def test_a_part_raised_by_its_note_holds_a_member() -> None:
    """The reader's raised copy is a tier too, while its header stays text."""
    marked, header = at_tier(_fragment("open"), {"privacy_tier": "open"}, "intimate")

    assert marked.privacy_tier is PrivacyTier.INTIMATE
    assert type(header["privacy_tier"]) is str


@pytest.mark.parametrize("tier", PrivacyTier)
@pytest.mark.parametrize("build", [_fragment, _page])
def test_a_dump_still_writes_the_plain_word(build: Any, tier: PrivacyTier) -> None:
    """What reaches a vault file is the string it always was."""
    from_text, from_member = build(tier.value), build(tier)

    assert type(from_text.model_dump(mode="json")["privacy_tier"]) is str
    assert from_text.model_dump(mode="json")["privacy_tier"] == tier.value
    assert f'"privacy_tier":"{tier.value}"' in from_text.model_dump_json()
    assert type(from_member.model_dump(mode="json")["privacy_tier"]) is str


def test_the_authorship_step_lowers_only_a_known_intimate() -> None:
    """The one gate whose ``True`` writes a lower tier (#1489) is unmoved.

    An unknown tier must stay as it is: reading it as ``intimate`` here would
    file it as ``personal`` for good.
    """
    other = _fragment("intimate", author=Authorship.OTHER)
    unknown = other.model_copy(update={"privacy_tier": "retired-tier"})

    assert _enforce_constraints(other).privacy_tier is PrivacyTier.PERSONAL
    assert _enforce_constraints(unknown).privacy_tier == "retired-tier"


@pytest.mark.parametrize("tier", PrivacyTier)
def test_the_router_gate_reads_text_and_member_alike(tier: PrivacyTier) -> None:
    """The cloud gate compares by value, whichever form reaches it."""
    assert gated_as_intimate(tier.value) is gated_as_intimate(tier)
    assert gated_as_intimate(tier) is (tier is PrivacyTier.INTIMATE)
