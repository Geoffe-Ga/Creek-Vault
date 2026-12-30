"""A mark on a note covers the parts it was split into (#2620)."""

from __future__ import annotations

import sqlite3
from typing import TYPE_CHECKING

import frontmatter
import pytest

from creek.author.checks import _raw_tiers, check_privacy_compliance
from creek.author.models import EvidenceBundle, EvidenceClaim
from creek.classify.classify_engine import run_classify
from creek.classify.llm import LLMClassifier
from creek.classify.llm.completion import Completion
from creek.classify.praxis_writer import write_praxis_pages
from creek.classify.privacy_filter import PrivacyTierOverride
from creek.config import CreekConfig, LLMConfig, LLMRoutingConfig
from creek.generate.skills import _read_all_fragments
from creek.generate.state import _load_fragments_admitted
from creek.generate.tags import TagGardenGenerator
from creek.generate.voice import VoiceExemplarCollector
from creek.generate.wavelength import load_fragments_from_vault
from creek.models import (
    Fragment,
    FragmentSource,
    MediumContract,
    PrivacyTier,
    SourcePlatform,
    VoiceClassification,
    VoiceRegister,
)
from creek.vault.index import open_index
from creek.vault.notes_above import NotesAbove
from creek.vault.reader import iter_vault_fragments
from creek.vault.tier_reading import as_private_as
from creek.vault.writer import VaultWriter
from creek_mcp.tools.classify_entry import _read_entry
from creek_mcp.tools.reflect import _load_reflection_corpus

if TYPE_CHECKING:
    from pathlib import Path

FAMILY = {"note": None, "part": "note", "part-of-part": "part", "other": None}


@pytest.fixture
def vault(tmp_path: Path) -> Path:
    """Return a vault with a note, its part, a part of that, and another note."""
    for folder in ("00-Creek-Meta", "01-Fragments"):
        (tmp_path / folder).mkdir()
    writer = VaultWriter(vault_path=tmp_path)
    for name, above in FAMILY.items():
        fragment = Fragment(
            id=name,
            title=name,
            source=FragmentSource(platform=SourcePlatform.MARKDOWN),
            privacy_tier="open" if name == "part-of-part" else "personal",
            parent_id=above,
            level="document" if above is None else "section",
            tags=["garden"],
            voice=VoiceClassification(
                voice_register=VoiceRegister.CONFESSIONAL, confidence="settled"
            ),
        )
        writer.write_fragment(
            fragment,
            f"These are the words of {name}.",
            extra_frontmatter={"classification_method": "llm"},
        )
    return tmp_path


def _files(vault: Path) -> dict[str, Path]:
    return {
        str(frontmatter.load(str(path))["id"]): path
        for path in (vault / "01-Fragments").rglob("*.md")
    }


def _mark(vault: Path, name: str, tier: str) -> None:
    """Do what the owner does: edit one line of one file."""
    path = _files(vault)[name]
    text = path.read_text(encoding="utf-8")
    old = str(frontmatter.loads(text)["privacy_tier"])
    path.write_text(
        text.replace(f"privacy_tier: {old}", f"privacy_tier: {tier}"), encoding="utf-8"
    )


def _on_disk(vault: Path) -> dict[str, str]:
    return {
        name: str(frontmatter.load(str(path))["privacy_tier"])
        for name, path in _files(vault).items()
    }


MARKED = dict.fromkeys(FAMILY, "intimate") | {"other": "personal"}


def test_every_reader_of_the_vault_sees_the_mark_at_once(vault: Path) -> None:
    """The shared loader raises the parts, in the fragment and its header."""
    _mark(vault, "note", "intimate")
    records = iter_vault_fragments(vault / "01-Fragments")
    assert {f.id: str(f.privacy_tier) for _, f, _, _ in records} == MARKED
    assert {f.id: raw["privacy_tier"] for _, f, _, raw in records} == MARKED


def test_the_index_sees_it_when_only_the_note_was_edited(vault: Path) -> None:
    """The parts' own files haven't changed, and their rows are stricter."""
    with open_index(vault) as index:
        index.refresh()
        assert index.tiers()["part"] == "personal"
        _mark(vault, "note", "intimate")
        index.refresh()
        assert index.tiers() == MARKED
        row = index.get("part-of-part")
        assert row is not None
        assert (row.privacy_tier, row.declared_tier) == ("intimate", "intimate")
        assert '"privacy_tier":"intimate"' in row.skeleton.replace(" ", "")


def test_a_part_read_again_stays_covered(vault: Path) -> None:
    """Touching a part's file doesn't bring its own looser mark back."""
    _mark(vault, "note", "intimate")
    with open_index(vault) as index:
        index.refresh()
        path = _files(vault)["part"]
        path.write_text(path.read_text(encoding="utf-8") + "\nMore.", encoding="utf-8")
        row = index.get("part")
        assert row is not None
        assert row.declared_tier == "intimate"
        again = index.upsert(path)
        assert again is not None
        assert again.declared_tier == "intimate"


def test_a_looser_mark_lowers_nothing(vault: Path) -> None:
    """Only the owner lowers a tier, one file at a time."""
    _mark(vault, "part", "intimate")
    _mark(vault, "note", "open")
    records = iter_vault_fragments(vault / "01-Fragments")
    tiers = {f.id: str(f.privacy_tier) for _, f, _, _ in records}
    assert (tiers["note"], tiers["part"]) == ("open", "intimate")


def test_reports_and_assistants_see_the_mark(vault: Path) -> None:
    """The readers with a walk of their own cover the parts as well."""
    _mark(vault, "note", "intimate")
    personal = PrivacyTierOverride.PERSONAL
    kept = load_fragments_from_vault(vault, override=personal)
    assert [fragment.id for fragment in kept] == ["other"]
    admitted = _load_fragments_admitted(vault / "01-Fragments", personal).admitted
    assert [fragment.id for fragment in admitted] == ["other"]
    entry = _load_reflection_corpus(vault).entry("part")
    assert entry is not None
    assert entry.metadata["privacy_tier"] == "intimate"
    records = _load_reflection_corpus(vault).retrieval_records()
    assert {f.id: str(f.privacy_tier) for f, _body in records} == MARKED
    assert _read_entry(vault, "part")[0] == "intimate"


def test_what_is_written_for_other_apps_leaves_the_parts_out(vault: Path) -> None:
    """Skill files, voice samples, tags and the style profile honour the mark."""
    personal = PrivacyTierOverride.PERSONAL
    collector = VoiceExemplarCollector(override=personal)
    assert len(collector.collect_all_exemplars(vault)) == len(FAMILY)
    _mark(vault, "note", "intimate")
    kept = [item.fragment.id for item in collector.collect_all_exemplars(vault)]
    assert kept == ["other"]
    files = sorted((vault / "01-Fragments").rglob("*.md"))
    assert {
        f.id: str(f.privacy_tier) for f, _body in _read_all_fragments(files)
    } == MARKED
    tags = TagGardenGenerator(vault, override=personal).scan_tags()
    named = {name for names in tags.tag_fragments.values() for name in names}
    assert named == {"other"}


@pytest.mark.parametrize("broken", [False, True])
def test_a_walk_asks_how_private_the_note_above_is(
    vault: Path, monkeypatch: pytest.MonkeyPatch, *, broken: bool
) -> None:
    """The index answers, and a walk does when the index can't."""
    if broken:

        def _fail(_path: Path) -> None:
            raise sqlite3.OperationalError

        monkeypatch.setattr("creek.vault.notes_above.open_index", _fail)
    _mark(vault, "note", "intimate")
    above = NotesAbove(vault)
    raw = {"parent_id": "note", "privacy_tier": "open"}
    assert above.mark(raw)["privacy_tier"] == "intimate"
    assert above.mark({**raw, "parent_id": "gone"})["privacy_tier"] == "open"
    assert above.mark({"privacy_tier": "open"}) == {"privacy_tier": "open"}


def test_a_draft_that_quotes_a_marked_part_is_stopped(vault: Path) -> None:
    """The last check before a draft goes out, with no classify pass in between."""
    evidence = EvidenceBundle(
        claims=[EvidenceClaim(claim="a claim", source_fragments=["part"])]
    )
    medium = MediumContract(medium="essay", default_privacy_tier=PrivacyTier.OPEN)
    _mark(vault, "note", "open")
    _mark(vault, "part", "open")
    draft = "As I wrote: These are the words of part."
    assert check_privacy_compliance(draft, evidence, vault, medium) == []
    _mark(vault, "note", "intimate")
    (finding,) = check_privacy_compliance(draft, evidence, vault, medium)
    assert (finding.dimension, finding.severity) == ("privacy_compliance", "HIGH")
    assert _raw_tiers({"part"}, vault) == {PrivacyTier.INTIMATE}


def test_a_practice_page_is_as_private_as_the_note(vault: Path) -> None:
    """The page quotes the part it was made from."""
    path = _files(vault)["part"]
    post = frontmatter.load(str(path))
    post.metadata |= {"praxis_potential": "explicit", "praxis_type": "commitment"}
    path.write_text(frontmatter.dumps(post), encoding="utf-8")
    _mark(vault, "note", "intimate")
    assert write_praxis_pages(vault).written == 1
    (page,) = (vault / "04-Praxis").rglob("*.md")
    assert frontmatter.load(str(page))["privacy_tier"] == "intimate"


def test_a_part_whose_note_is_gone_keeps_its_own_mark(vault: Path) -> None:
    """Nothing is known about a note that isn't there."""
    _files(vault)["part"].unlink()
    records = iter_vault_fragments(vault / "01-Fragments")
    assert {f.id: str(f.privacy_tier) for _, f, _, _ in records} == {
        "note": "personal",
        "part-of-part": "open",
        "other": "personal",
    }


def _config() -> CreekConfig:
    """Return a config that sorts in the cloud and keeps a local default."""
    return CreekConfig(
        llm=LLMRoutingConfig(
            default=LLMConfig(provider="ollama", model="local"),
            classification=LLMConfig(provider="anthropic", model="cloud"),
        )
    )


@pytest.mark.parametrize("force", [False, True])
def test_no_part_of_a_marked_note_goes_to_the_cloud(
    vault: Path, monkeypatch: pytest.MonkeyPatch, *, force: bool
) -> None:
    """A pass writes the mark into the parts before it asks anyone anything."""
    seen: list[tuple[str, str]] = []

    class _Provider:
        available = True

        def __init__(self, config: LLMConfig) -> None:
            self.name = str(config.provider)

        def complete(self, prompt: str, **_more: object) -> Completion:
            seen.append((self.name, prompt))
            return Completion(text="{}")

    monkeypatch.setenv("CREEK_CLOUD_CONSENT", "1")
    monkeypatch.setattr(
        "creek.classify.llm.orchestrator.build_provider",
        _Provider,
    )
    monkeypatch.setattr(LLMClassifier, "RETRY_DELAY", 0.0)
    config = _config()
    run_classify(vault_path=vault, config=config, method="llm", force=False)
    _mark(vault, "note", "intimate")
    seen.clear()
    run_classify(vault_path=vault, config=config, method="llm", force=force)
    assert _on_disk(vault)["part"] == "intimate"
    in_the_cloud = "\n".join(text for provider, text in seen if provider != "ollama")
    family = [name for name in FAMILY if name != "other"]
    assert not any(f"These are the words of {name}." in in_the_cloud for name in family)
    assert bool(seen) == force


@pytest.mark.parametrize(
    ("own", "above", "expected"),
    [
        ("personal", "intimate", "intimate"),
        ("open", "personal", "personal"),
        ("open", "a typo", "intimate"),
        ("intimate", "open", None),
        ("personal", "personal", None),
        ("a typo", "intimate", None),
    ],
)
def test_the_stricter_of_the_two(own: str, above: str, expected: str | None) -> None:
    """An unknown mark is as strict as it gets."""
    assert as_private_as(own, above) == expected
