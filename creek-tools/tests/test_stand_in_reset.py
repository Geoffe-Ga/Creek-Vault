"""The owner-triggered stand-in reset (#2163).

Fixture vaults are written by hand with the exact frontmatter each deleted
stand-in (and each model writer) left, so every test is deterministic. The
mixed-vault test is the one the issue asks for: model output and the owner's
own notes survive while every stand-in output goes.
"""

from __future__ import annotations

import hashlib
import os
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest
import yaml

from creek.generate.voice import (
    _PROFILE_FILENAME_SUFFIX,
    VOICE_REGISTERS,
    _sample_digest,
)
from creek.vault.mutations import ContentMutationBusyError
from creek.vault.stand_in_reset import (
    RESET_METHOD,
    StandInCategory,
    reset_stand_ins,
)
from tests.test_mcp_content_mutation import (
    _content_lock_held_elsewhere,
    _shorten_lock_wait,
)

if TYPE_CHECKING:
    from pathlib import Path

_RULES_BODY = "\nI will sit every morning.\n\n#practice  \n"
"""A body with trailing whitespace the rewrite must keep byte for byte."""


def _note(path: Path, meta: dict[str, object], body: str = "\nBody.\n") -> Path:
    """Write a Markdown note with *meta* frontmatter and return its path."""
    path.parent.mkdir(parents=True, exist_ok=True)
    header = yaml.safe_dump(meta, sort_keys=False)
    path.write_text(f"---\n{header}---{body}", encoding="utf-8")
    return path


@pytest.fixture
def vault(tmp_path: Path) -> Path:
    """An initialised (marker-bearing) empty vault."""
    root = tmp_path / "vault"
    marker = root / "00-Creek-Meta" / "creek_config.yaml"
    marker.parent.mkdir(parents=True)
    marker.write_text("vault_path: .\n", encoding="utf-8")
    return root


def _rules_fragment(vault: Path, name: str = "rules.md") -> Path:
    """A fragment the keyword classifier, regex praxis and audience wrote."""
    return _note(
        vault / "01-Fragments" / "Journal" / name,
        {
            "type": "fragment",
            "id": "frag-rules",
            "title": "Morning",
            "privacy_tier": "personal",
            "tags": ["practice"],
            "frequency": {"primary": "F3", "secondary": ["F7"]},
            "wavelength": {"phase": "rising", "mode": "doing"},
            "voice": {"voice_register": "analytical", "confidence": "conviction"},
            "praxis_potential": "explicit",
            "praxis_type": "habit",
            "audience": "private",
            "classification_method": "rules",
            "classified_at": "2026-01-01T00:00:00-08:00",
        },
        _RULES_BODY,
    )


def _llm_fragment(vault: Path) -> Path:
    """A fragment the model classified."""
    return _note(
        vault / "01-Fragments" / "Journal" / "llm.md",
        {
            "type": "fragment",
            "id": "frag-llm",
            "frequency": {"primary": "F2", "secondary": []},
            "praxis_potential": "explicit",
            "audience": "private",
            "classification_method": "llm",
        },
    )


def _keyword_praxis_page(vault: Path, status: str = "proposed") -> Path:
    """A ``04-Praxis`` page the pre-#2183 writer made, unstamped."""
    return _note(
        vault / "04-Praxis" / "Daily" / "morning.md",
        {
            "type": "praxis",
            "id": "praxis-frag-rules",
            "title": "I will sit every morning.",
            "derived_from": ["frag-rules"],
            "status": status,
        },
    )


def _model_praxis_page(vault: Path) -> Path:
    """A page the model-only writer stamped."""
    return _note(
        vault / "04-Praxis" / "Seasonal" / "pledge.md",
        {
            "type": "praxis",
            "id": "praxis-frag-llm",
            "derived_from": ["frag-llm"],
            "status": "proposed",
            "derived_by": "model",
        },
    )


def _decision(vault: Path, name: str, **meta: object) -> Path:
    """A decision note under ``08-Decisions/Active``."""
    return _note(
        vault / "08-Decisions" / "Active" / name,
        {"type": "decision", "id": name, "status": "sensing", **meta},
    )


def _paradox(vault: Path, name: str, **meta: object) -> Path:
    """A paradox note under ``10-Liminal/Paradoxes``."""
    return _note(
        vault / "10-Liminal" / "Paradoxes" / name,
        {
            "type": "paradox",
            "fragments": ["a", "b"],
            "detected_date": "2026-01-01",
            **meta,
        },
    )


def _register_samples(vault: Path, *, stamped: bool) -> tuple[Path, Path, Path]:
    """A register folder: summary, one recorded copy, one hand-placed file."""
    folder = vault / "07-Voice" / "Register-Samples" / "analytical"
    meta: dict[str, object] = {
        "type": "voice-register-summary",
        "exemplar_digests": [_sample_digest("frag-sample")],
    }
    if stamped:
        meta["derived_by"] = "model"
    summary = _note(folder / "_Summary.md", meta)
    copy = _note(folder / "frag-sample.md", {"type": "fragment", "id": "frag-sample"})
    mine = _note(folder / "my-favourite.md", {"type": "fragment", "id": "mine"})
    return summary, copy, mine


_PROFILE_WRITTEN = datetime(2026, 10, 4, 9, 30, 15, 250000, tzinfo=UTC)
"""When every fixture profile says it was written."""


def _voice_profile(
    vault: Path,
    register: str = "analytical",
    *,
    saved_after: timedelta = timedelta(0),
    **meta: object,
) -> Path:
    """A profile as the deleted keyword report left it, last saved *saved_after*."""
    path = _note(
        vault / "07-Voice" / f"{register}-profile.md",
        {
            "exemplar_count": 1,
            "generated_date": _PROFILE_WRITTEN.isoformat(),
            "register": register,
            "tags": ["voice", "voice-profile", register],
            "type": "voice_profile",
            **meta,
        },
        "\n\n### Metaphor Families\n\n- **water**: current, flood, wave\n",
    )
    saved = (_PROFILE_WRITTEN + saved_after).timestamp()
    os.utime(path, (saved, saved))
    return path


def _counts(vault: Path, *, dry_run: bool) -> dict[str, tuple[int, int]]:
    """Run the reset and return ``{category: (cleared, unverified)}``."""
    report = reset_stand_ins(vault, dry_run=dry_run)
    assert report.dry_run is dry_run
    return {c.value: (n.cleared, n.unverified) for c, n in report.counts.items()}


def _snapshot(vault: Path) -> dict[str, bytes]:
    """Every file's bytes, by vault-relative path, locks excluded."""
    return {
        str(path.relative_to(vault)): path.read_bytes()
        for path in sorted(vault.rglob("*"))
        if path.is_file() and "locks" not in path.parts
    }


class TestClassifications:
    """A ``rules`` fragment is reset; its body, tier and tags are kept."""

    def test_rules_fragment_is_reset_to_unclassified(self, vault: Path) -> None:
        path = _rules_fragment(vault)
        assert _counts(vault, dry_run=False)["classifications"] == (1, 0)
        text = path.read_text(encoding="utf-8")
        header, _, body = text[4:].partition("\n---")
        meta = yaml.safe_load(header)
        assert meta["classification_method"] == RESET_METHOD
        assert meta["frequency"] == {"primary": "unclassified", "secondary": []}
        assert meta["wavelength"]["phase"] == "unclassified"
        assert meta["wavelength"]["mode"] == "unclassified"
        assert meta["voice"] == {"voice_register": None, "confidence": None}
        assert meta["praxis_potential"] == "none"
        for gone in ("praxis_type", "audience", "classified_at"):
            assert gone not in meta
        assert meta["privacy_tier"] == "personal"
        assert meta["tags"] == ["practice"]
        assert meta["id"] == "frag-rules"
        assert body == _RULES_BODY

    def test_llm_and_manual_fragments_are_untouched(self, vault: Path) -> None:
        llm = _llm_fragment(vault)
        manual = _note(
            vault / "01-Fragments" / "m.md",
            {"id": "m", "classification_method": "manual", "audience": "mixed"},
        )
        before = (llm.read_bytes(), manual.read_bytes())
        assert _counts(vault, dry_run=False)["classifications"] == (0, 0)
        assert (llm.read_bytes(), manual.read_bytes()) == before

    def test_unparseable_fragment_is_left_alone(self, vault: Path) -> None:
        bad = vault / "01-Fragments" / "bad.md"
        bad.parent.mkdir(parents=True)
        bad.write_text("---\nclassification_method: [rules\n---\nx\n", "utf-8")
        before = bad.read_bytes()
        assert _counts(vault, dry_run=False)["classifications"] == (0, 0)
        assert bad.read_bytes() == before

    @pytest.mark.parametrize(
        "text",
        ["no header\n", "---\nunterminated: true\n", "---\n- a list\n---\n"],
    )
    def test_headerless_shapes_are_ignored(self, vault: Path, text: str) -> None:
        path = vault / "01-Fragments" / "odd.md"
        path.parent.mkdir(parents=True)
        path.write_text(text, encoding="utf-8")
        assert _counts(vault, dry_run=False)["classifications"] == (0, 0)
        assert path.read_text(encoding="utf-8") == text

    def test_undecodable_file_is_left_alone(self, vault: Path) -> None:
        path = vault / "01-Fragments" / "bin.md"
        path.parent.mkdir(parents=True)
        path.write_bytes(b"---\nclassification_method: rules\n---\n\xff\xfe")
        assert _counts(vault, dry_run=False)["classifications"] == (0, 0)


class TestPraxisPages:
    """Only the old writer's untouched shape is removed."""

    def test_unstamped_generated_page_is_removed(self, vault: Path) -> None:
        page = _keyword_praxis_page(vault)
        assert _counts(vault, dry_run=False)["praxis-pages"] == (1, 0)
        assert not page.exists()

    def test_model_page_is_kept(self, vault: Path) -> None:
        page = _model_praxis_page(vault)
        assert _counts(vault, dry_run=False)["praxis-pages"] == (0, 0)
        assert page.exists()

    def test_promoted_page_is_listed_not_removed(self, vault: Path) -> None:
        page = _keyword_praxis_page(vault, status="active")
        assert _counts(vault, dry_run=False)["praxis-pages"] == (0, 1)
        assert page.exists()

    def test_hand_written_page_is_listed_not_removed(self, vault: Path) -> None:
        page = _note(
            vault / "04-Praxis" / "Daily" / "mine.md",
            {"type": "praxis", "id": "my-practice", "status": "proposed"},
        )
        multi = _note(
            vault / "04-Praxis" / "Daily" / "two.md",
            {"id": "praxis-a", "derived_from": ["a", "b"], "status": "proposed"},
        )
        unreadable = vault / "04-Praxis" / "Daily" / "broken.md"
        unreadable.write_text("---\n: [\n---\n", encoding="utf-8")
        assert _counts(vault, dry_run=False)["praxis-pages"] == (0, 3)
        assert page.exists()
        assert multi.exists()
        assert unreadable.exists()


class TestDecisions:
    """Keyword-detected notes at ``sensing`` go; the rest stay."""

    def test_keyword_decision_is_removed(self, vault: Path) -> None:
        note = _decision(vault, "k.md", detection_method="keyword+pattern")
        assert _counts(vault, dry_run=False)["decisions"] == (1, 0)
        assert not note.exists()

    def test_model_owner_and_engaged_notes_stay(self, vault: Path) -> None:
        model = _decision(vault, "m.md", detection_method="model", judged_by="x")
        owner = _decision(vault, "o.md")
        engaged = _decision(
            vault, "e.md", detection_method="keyword", status="deliberating"
        )
        assert _counts(vault, dry_run=False)["decisions"] == (0, 1)
        assert model.exists()
        assert owner.exists()
        assert engaged.exists()


class TestParadoxes:
    """The rule detector's notes go; the model's and the owner's stay."""

    def test_rule_paradox_is_removed(self, vault: Path) -> None:
        note = _paradox(vault, "rule.md")
        assert _counts(vault, dry_run=False)["paradoxes"] == (1, 0)
        assert not note.exists()

    def test_model_owner_and_odd_notes_stay(self, vault: Path) -> None:
        model = _paradox(vault, "model.md", detection_method="model")
        odd = _paradox(vault, "odd.md", detection_method="rule")
        owner = _note(
            vault / "10-Liminal" / "Paradoxes" / "mine.md", {"type": "paradox"}
        )
        other = _note(vault / "10-Liminal" / "Paradoxes" / "x.md", {"type": "note"})
        assert _counts(vault, dry_run=False)["paradoxes"] == (0, 1)
        for path in (model, odd, owner, other):
            assert path.exists()


class TestUnreadableNotes:
    """An unreadable note in a narrowly scoped folder is listed, never touched.

    ``classifications`` is the exception: ``01-Fragments`` is the whole corpus,
    and :class:`TestClassifications` pins that its unparseable notes are
    skipped uncounted.
    """

    @pytest.mark.parametrize(
        ("category", "parts"),
        [
            ("praxis-pages", ("04-Praxis", "Daily")),
            ("decisions", ("08-Decisions", "Active")),
            ("paradoxes", ("10-Liminal", "Paradoxes")),
            ("voice-lexicon", ("07-Voice", "Lexicon")),
            ("rhetorical-patterns", ("07-Voice", "Rhetorical-Patterns")),
        ],
    )
    @pytest.mark.parametrize(
        "content",
        [b"---\n: [\n---\n", b"---\ntype: lexicon\n---\n\xff\xfe"],
        ids=["malformed-yaml", "undecodable"],
    )
    def test_is_counted_unverified_and_left_intact(
        self, vault: Path, category: str, parts: tuple[str, ...], content: bytes
    ) -> None:
        path = vault.joinpath(*parts, "broken.md")
        path.parent.mkdir(parents=True)
        path.write_bytes(content)
        for dry_run in (True, False):
            assert _counts(vault, dry_run=dry_run)[category] == (0, 1)
        assert path.read_bytes() == content


class TestVoice:
    """Unstamped generator notes and register copies go."""

    def test_unstamped_lexicon_and_patterns_are_removed(self, vault: Path) -> None:
        glossary = _note(
            vault / "07-Voice" / "Lexicon" / "glossary.md", {"type": "lexicon"}
        )
        family = _note(
            vault / "07-Voice" / "Lexicon" / "Metaphors" / "water.md",
            {"type": "metaphor-family"},
        )
        patterns = _note(
            vault / "07-Voice" / "Rhetorical-Patterns" / "settled.md",
            {"type": "rhetorical_patterns"},
        )
        counts = _counts(vault, dry_run=False)
        assert counts["voice-lexicon"] == (2, 0)
        assert counts["rhetorical-patterns"] == (1, 0)
        for path in (glossary, family, patterns):
            assert not path.exists()

    def test_stamped_and_owner_notes_stay(self, vault: Path) -> None:
        stamped = _note(
            vault / "07-Voice" / "Lexicon" / "glossary.md",
            {"type": "lexicon", "derived_by": "model"},
        )
        mine = _note(vault / "07-Voice" / "Lexicon" / "words.md", {"title": "mine"})
        counts = _counts(vault, dry_run=False)
        assert counts["voice-lexicon"] == (0, 0)
        assert stamped.exists()
        assert mine.exists()

    def test_unstamped_register_clears_summary_and_recorded_copies(
        self, vault: Path
    ) -> None:
        summary, copy, mine = _register_samples(vault, stamped=False)
        assert _counts(vault, dry_run=False)["register-samples"] == (2, 0)
        assert not summary.exists()
        assert not copy.exists()
        assert mine.exists()

    def test_stamped_register_is_kept(self, vault: Path) -> None:
        paths = _register_samples(vault, stamped=True)
        assert _counts(vault, dry_run=False)["register-samples"] == (0, 0)
        assert all(path.exists() for path in paths)

    def test_unreadable_summary_is_listed(self, vault: Path) -> None:
        folder = vault / "07-Voice" / "Register-Samples" / "analytical"
        folder.mkdir(parents=True)
        (folder / "_Summary.md").write_text("---\n: [\n---\n", encoding="utf-8")
        copy = _note(folder / "frag-sample.md", {"id": "frag-sample"})
        assert _counts(vault, dry_run=False)["register-samples"] == (0, 1)
        assert copy.exists()

    def test_owner_summary_of_another_type_stays(self, vault: Path) -> None:
        folder = vault / "07-Voice" / "Register-Samples" / "analytical"
        summary = _note(folder / "_Summary.md", {"type": "my-notes"})
        assert _counts(vault, dry_run=False)["register-samples"] == (0, 0)
        assert summary.exists()

    def test_digest_matches_the_voice_collectors(self) -> None:
        assert _sample_digest("frag-x") == hashlib.sha256(b"frag-x").hexdigest()


class TestVoiceProfiles:
    """A profile no model could have judged goes unless the owner saved it."""

    @pytest.mark.parametrize("register", VOICE_REGISTERS)
    def test_a_keyword_profile_is_removed(self, vault: Path, register: str) -> None:
        profile = _voice_profile(vault, register)
        assert profile.name == f"{register}{_PROFILE_FILENAME_SUFFIX}"
        assert _counts(vault, dry_run=True)["voice-profiles"] == (1, 0)
        assert profile.exists()
        assert _counts(vault, dry_run=False)["voice-profiles"] == (1, 0)
        assert not profile.exists()
        assert _counts(vault, dry_run=False)["voice-profiles"] == (0, 0)

    @pytest.mark.parametrize("judged", [True, False])
    def test_a_profile_that_says_whether_it_was_judged_stays(
        self, vault: Path, judged: bool
    ) -> None:
        """``judged: false`` is today's measurements-only profile, not a stand-in's."""
        profile = _voice_profile(vault, judged=judged)
        assert _counts(vault, dry_run=False)["voice-profiles"] == (0, 0)
        assert profile.exists()

    def test_an_owners_own_note_stays(self, vault: Path) -> None:
        named = _voice_profile(vault, type="my-notes")
        beside = _voice_profile(vault, "how-i-write")
        assert _counts(vault, dry_run=False)["voice-profiles"] == (0, 0)
        assert named.exists()
        assert beside.exists()

    @pytest.mark.parametrize(
        "saved_after", [timedelta(minutes=1), timedelta(days=30), timedelta(days=-1)]
    )
    def test_a_profile_saved_at_another_time_is_listed_not_removed(
        self, vault: Path, saved_after: timedelta
    ) -> None:
        profile = _voice_profile(vault, saved_after=saved_after)
        before = profile.read_bytes()
        assert _counts(vault, dry_run=False)["voice-profiles"] == (0, 1)
        assert profile.read_bytes() == before

    @pytest.mark.parametrize(
        "written",
        [None, "in the autumn", "2026-10-04T09:30:15", 20261004, _PROFILE_WRITTEN],
        ids=["missing", "prose", "no-zone", "number", "retyped-as-a-date"],
    )
    def test_a_profile_without_the_writers_own_date_is_listed(
        self, vault: Path, written: object
    ) -> None:
        profile = _voice_profile(vault, generated_date=written)
        assert _counts(vault, dry_run=False)["voice-profiles"] == (0, 1)
        assert profile.exists()

    def test_an_unreadable_profile_is_listed(self, vault: Path) -> None:
        path = vault / "07-Voice" / "raw-profile.md"
        path.parent.mkdir(parents=True)
        path.write_bytes(b"---\n: [\n---\n")
        assert _counts(vault, dry_run=False)["voice-profiles"] == (0, 1)
        assert path.exists()

    def test_a_linked_profile_is_never_followed(
        self, vault: Path, tmp_path: Path
    ) -> None:
        outside = _voice_profile(tmp_path / "elsewhere")
        (vault / "07-Voice").mkdir()
        os.symlink(outside, vault / "07-Voice" / "analytical-profile.md")
        assert _counts(vault, dry_run=False)["voice-profiles"] == (0, 0)
        assert outside.exists()

    def test_a_caller_that_cannot_be_told_leaves_them_alone(self, vault: Path) -> None:
        """Nothing is removed that the report could not name (contract 0.68)."""
        profile = _voice_profile(vault)
        report = reset_stand_ins(vault, dry_run=False, voice_profiles=False)
        assert list(report.counts) == [
            category
            for category in StandInCategory
            if category is not StandInCategory.VOICE_PROFILES
        ]
        assert profile.exists()


class TestClusterNames:
    """Thread and eddy names are listed, never changed."""

    def test_named_pages_are_listed_and_untouched(self, vault: Path) -> None:
        thread = _note(
            vault / "02-Threads" / "t.md", {"type": "thread", "title": "Grief"}
        )
        eddy = _note(vault / "03-Eddies" / "e.md", {"type": "eddy", "tags": []})
        pending = _note(
            vault / "03-Eddies" / "p.md", {"type": "eddy", "tags": ["needs-name"]}
        )
        other = _note(vault / "03-Eddies" / "o.md", {"type": "note"})
        before = _snapshot(vault)
        assert _counts(vault, dry_run=False)["cluster-names"] == (0, 2)
        assert _snapshot(vault) == before
        for path in (thread, eddy, pending, other):
            assert path.exists()


def _mixed_vault(vault: Path) -> dict[str, Path]:
    """A vault holding stand-in output, model output and the owner's notes."""
    return {
        "rules": _rules_fragment(vault),
        "llm": _llm_fragment(vault),
        "keyword_praxis": _keyword_praxis_page(vault),
        "model_praxis": _model_praxis_page(vault),
        "keyword_decision": _decision(vault, "k.md", detection_method="keyword"),
        "model_decision": _decision(vault, "m.md", detection_method="model"),
        "owner_decision": _decision(vault, "o.md"),
        "rule_paradox": _paradox(vault, "r.md"),
        "model_paradox": _paradox(vault, "m.md", detection_method="model"),
        "keyword_profile": _voice_profile(vault),
        "model_profile": _voice_profile(vault, "raw", judged=True),
        "owner_note": _note(vault / "Inbox" / "thoughts.md", {"title": "mine"}),
        "sync": _note(
            vault / "10-Liminal" / "Synchronicities" / "s.md",
            {"type": "synchronicity"},
        ),
    }


class TestMixedVault:
    """Dry run first, then apply: stand-ins go, model and owner notes stay."""

    def test_dry_run_counts_and_changes_nothing(self, vault: Path) -> None:
        _mixed_vault(vault)
        before = _snapshot(vault)
        counts = _counts(vault, dry_run=True)
        assert counts["classifications"] == (1, 0)
        assert counts["praxis-pages"] == (1, 0)
        assert counts["decisions"] == (1, 0)
        assert counts["paradoxes"] == (1, 0)
        assert counts["voice-profiles"] == (1, 0)
        assert _snapshot(vault) == before

    def test_apply_matches_the_dry_run_and_spares_model_and_owner(
        self, vault: Path
    ) -> None:
        paths = _mixed_vault(vault)
        kept = (
            "llm",
            "model_praxis",
            "model_decision",
            "owner_decision",
            "model_paradox",
            "model_profile",
            "owner_note",
            "sync",
        )
        before = {name: paths[name].read_bytes() for name in kept}
        dry = _counts(vault, dry_run=True)
        assert _counts(vault, dry_run=False) == dry
        for name in (
            "keyword_praxis",
            "keyword_decision",
            "rule_paradox",
            "keyword_profile",
        ):
            assert not paths[name].exists()
        assert {name: paths[name].read_bytes() for name in kept} == before

    def test_second_run_finds_nothing(self, vault: Path) -> None:
        _mixed_vault(vault)
        reset_stand_ins(vault, dry_run=False)
        after_first = _snapshot(vault)
        counts = _counts(vault, dry_run=False)
        assert all(cleared == 0 for cleared, _ in counts.values())
        assert _snapshot(vault) == after_first

    def test_report_lists_every_category_in_order(self, vault: Path) -> None:
        report = reset_stand_ins(vault, dry_run=True)
        assert list(report.counts) == list(StandInCategory)


class TestGuards:
    """Not a vault, a busy vault and symlinks."""

    def test_refuses_a_directory_that_is_not_a_vault(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="does not appear to be a Creek vault"):
            reset_stand_ins(tmp_path, dry_run=True)

    def test_busy_vault_refuses_before_reading(
        self, vault: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _shorten_lock_wait(monkeypatch, "creek.vault.mutations")
        path = _rules_fragment(vault)
        before = path.read_bytes()
        with (
            _content_lock_held_elsewhere(vault),
            pytest.raises(ContentMutationBusyError),
        ):
            reset_stand_ins(vault, dry_run=False)
        assert path.read_bytes() == before

    def test_symlinked_notes_and_folders_are_never_followed(
        self, vault: Path, tmp_path: Path
    ) -> None:
        outside = _keyword_praxis_page(tmp_path / "elsewhere")
        (vault / "04-Praxis" / "Daily").mkdir(parents=True)
        os.symlink(outside, vault / "04-Praxis" / "Daily" / "link.md")
        os.symlink(outside.parent.parent, vault / "08-Decisions")
        assert _counts(vault, dry_run=False)["praxis-pages"] == (0, 0)
        assert outside.exists()
