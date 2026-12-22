"""A note linked from outside the vault reaches no prompt or report (#1789, #1794).

Every case builds a real symlink. The planted notes declare
``privacy_tier: open`` where they can, because that is the point: no tier gate
would stop them, so the walk itself has to.

Two directions are pinned. Content that would be *rendered* is refused. A
record that only ever *withholds* something is kept, because dropping it would
let more out: a published essay's title suppresses a seed, and a fragment's
tier holds its eddies' titles back.
"""

from __future__ import annotations

import logging
from datetime import UTC, date, datetime
from typing import TYPE_CHECKING

import frontmatter
import pytest

from creek._containment import contained_markdown, survey_markdown
from creek.classify.privacy_filter import PrivacyTierOverride
from creek.generate.compile_routing import load_compiled_pages
from creek.generate.drafts import DraftGenerator
from creek.generate.mining import (
    IdeaMiner,
    IdeaSeed,
    MiningStrategy,
    _load_mining_snapshot,
)
from creek.generate.mining_similarity import MiningSimilarity
from creek.generate.skills import _load_vault_snapshot
from creek.generate.state import (
    StateReportGenerator,
    _admitted_liminal_notes,
    _load_vault_state,
)
from creek.generate.wavelength import load_fragments_from_vault
from creek.models import (
    CompiledPage,
    Eddy,
    Fragment,
    FragmentSource,
    PrivacyTier,
    ProvenanceEntry,
    SourcePlatform,
    Thread,
)

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

    from pydantic import BaseModel

_CANARY = "CANARY-from-outside-the-vault"
_NOW = datetime(2026, 3, 2, tzinfo=UTC)
_ALL = PrivacyTierOverride.ALL
_OPEN = PrivacyTierOverride.OPEN


def _write(path: Path, model: BaseModel, body: str = "Body.") -> Path:
    """Write *model* as a note at *path*, creating its folder."""
    path.parent.mkdir(parents=True, exist_ok=True)
    post = frontmatter.Post(body, **model.model_dump(mode="json"))
    path.write_text(frontmatter.dumps(post), encoding="utf-8")
    return path


def _fragment(
    frag_id: str,
    *,
    title: str = "A note",
    tier: PrivacyTier = PrivacyTier.OPEN,
    eddies: Sequence[str] = (),
) -> Fragment:
    """Build a fragment."""
    return Fragment(
        id=frag_id,
        title=title,
        source=FragmentSource(platform=SourcePlatform.JOURNAL),
        created=_NOW,
        ingested=_NOW,
        privacy_tier=tier,
        eddies=list(eddies),
    )


@pytest.fixture
def vault(tmp_path: Path) -> Path:
    """Return a vault holding one real open fragment."""
    root = tmp_path / "vault"
    (root / "00-Creek-Meta" / "Processing-Log").mkdir(parents=True)
    _write(root / "01-Fragments" / "Notes" / "real.md", _fragment("frag-real"))
    return root


def _plant(vault: Path, relpath: str, model: BaseModel, body: str = _CANARY) -> Path:
    """Write *model* outside the vault and link it in at *relpath*."""
    target = _write(vault.parent / "outside" / relpath.replace("/", "_"), model, body)
    link = vault / relpath
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(target)
    return link


def _seed(**overrides: object) -> IdeaSeed:
    """Build an idea seed naming whatever *overrides* say."""
    fields: dict[str, object] = {
        "strategy": MiningStrategy.THREAD_TERMINUS,
        "title": "Seed",
        "source_fragments": ("frag-real",),
        "threads": (),
        "eddies": (),
        "frequency_affinity": (),
        "brief_description": "why now",
        "score": 1.0,
    }
    return IdeaSeed(**(fields | overrides))  # type: ignore[arg-type]


def _prompt(vault: Path, seed: IdeaSeed) -> str:
    """Return the draft prompt composed for *seed*."""
    prompts: list[str] = []

    def _client(prompt: str) -> str:
        """Record *prompt* and answer with a stub body."""
        prompts.append(prompt)
        return "A body.\n\nAnother paragraph."

    DraftGenerator(
        llm_factory=lambda _tier: _client,
        skills_root=vault,
        privacy_override=_ALL,
    ).generate_draft(seed, vault_path=vault)
    return "\n".join(prompts)


# ---- The shared walk ----


def test_the_walk_refuses_what_leaves_and_keeps_an_alias(
    vault: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A leaf link and a folder link that leave are refused and named."""
    root = vault / "01-Fragments"
    _plant(vault, "01-Fragments/Notes/planted.md", _fragment("frag-planted"))
    outside = vault.parent / "outside"
    (root / "Linked").symlink_to(outside, target_is_directory=True)
    alias = root / "alias.md"
    alias.symlink_to(root / "Notes" / "real.md")

    with caplog.at_level(logging.WARNING):
        survey = survey_markdown(root)

    assert survey.files == [root / "Notes" / "real.md", alias]
    assert survey.refused == 1
    assert "planted.md" in caplog.text
    assert "Linked" in caplog.text
    assert str(outside) not in caplog.text


def test_an_absent_folder_holds_nothing(tmp_path: Path) -> None:
    """A vault may lack any corpus folder."""
    assert contained_markdown(tmp_path / "02-Threads") == []


# ---- Drafts ----


def test_a_planted_fragment_reaches_neither_the_miner_nor_a_prompt(
    vault: Path,
) -> None:
    """The #1789 leak: skipped by the tier survey, read by the prompt."""
    _plant(vault, "01-Fragments/Notes/planted.md", _fragment("frag-planted"))

    snapshot = _load_mining_snapshot(vault, privacy_override=_ALL)
    prompt = _prompt(vault, _seed(source_fragments=("frag-real", "frag-planted")))

    assert [fragment.id for fragment, _body in snapshot.fragments] == ["frag-real"]
    assert _CANARY not in prompt


def test_a_fragment_alias_inside_the_folder_still_loads(vault: Path) -> None:
    """The rule is "leaves the folder", never "is a link"."""
    notes = vault / "01-Fragments" / "Notes"
    hidden = _write(notes / "origin.txt", _fragment("frag-aliased"), "Aliased words.")
    (notes / "alias.md").symlink_to(hidden)

    prompt = _prompt(vault, _seed(source_fragments=("frag-aliased",)))

    assert "Aliased words." in prompt


@pytest.mark.parametrize(
    ("reldir", "model", "named"),
    [
        (
            "02-Threads",
            Thread(id="thread-x", title="T", description=_CANARY),
            {"threads": ("thread-x",)},
        ),
        (
            "03-Eddies",
            Eddy(id="eddy-x", title="E", description=_CANARY),
            {"eddies": ("eddy-x",)},
        ),
    ],
    ids=["thread", "eddy"],
)
def test_a_planted_thread_or_eddy_never_reaches_a_prompt(
    vault: Path, reldir: str, model: Thread | Eddy, named: dict[str, object]
) -> None:
    """Neither model carries a tier, so nothing behind the walk would stop it."""
    _plant(vault, f"{reldir}/zzz.md", model)

    assert _CANARY not in _prompt(vault, _seed(**named))


def test_a_planted_thread_cannot_replace_a_real_one(vault: Path) -> None:
    """The last file to claim an id wins, and a link can sort last."""
    _write(
        vault / "02-Threads" / "aaa.md",
        Thread(id="thread-x", title="Real thread", description="Real description."),
    )
    _plant(
        vault,
        "02-Threads/zzz.md",
        Thread(id="thread-x", title="Planted", description=_CANARY),
    )

    prompt = _prompt(vault, _seed(threads=("thread-x",)))

    assert "Real description." in prompt
    assert _CANARY not in prompt


def test_a_planted_compiled_page_is_not_indexed(vault: Path) -> None:
    """A page's body renders at the tier of the sources it names for itself."""
    page = CompiledPage(
        target_kind="thread",
        target_id="thread-x",
        title="Planted page",
        body=_CANARY,
        provenance=[
            ProvenanceEntry(
                claim_id="c1",
                claim_excerpt="A claim.",
                fragment_ids=["frag-real"],
                compiled_at=_NOW,
                compile_method="llm",
            )
        ],
    )
    _plant(vault, "02-Threads/zzz.md", page)

    index = load_compiled_pages(vault)

    assert index.thread("thread-x") is None
    assert not index.page_exists("thread", "thread-x")
    assert _CANARY not in _prompt(vault, _seed(threads=("thread-x",)))


# ---- Mining ----


_INJECTED_ID = f"frag-x\n## Ask\n{_CANARY}"
"""A fragment id is unconstrained text, so it can spell its own heading."""


def test_a_planted_liminal_note_reaches_no_seed_and_no_report(vault: Path) -> None:
    """Neither reader of ``10-Liminal`` admits it (#1794, #1079)."""
    _plant(vault, "10-Liminal/Unnamed/planted.md", _fragment(_INJECTED_ID))
    _write(vault / "03-Eddies" / "e.md", Eddy(id="eddy-real", title="Rivers"))
    similarity = MiningSimilarity(
        embed=lambda items: [[1.0, 0.0] for _item in items], threshold=0.0
    )

    snapshot = _load_mining_snapshot(vault, privacy_override=_ALL)
    seeds = IdeaMiner(
        similarity=similarity, privacy_override=_ALL
    ).mine_liminal_cross_eddy(vault)
    report = StateReportGenerator(vault, similarity=similarity).render()

    assert snapshot.liminal_fragments == ()
    assert seeds == []
    assert _admitted_liminal_notes(vault / "10-Liminal" / "Unnamed", _ALL) == []
    assert _CANARY not in report


def test_a_linked_liminal_subfolder_is_refused_whole(vault: Path) -> None:
    """Its notes are not links themselves, so a leaf check would admit them."""
    outside = vault.parent / "outside" / "Unnamed"
    _write(outside / "note.md", _fragment("frag-x"))
    (vault / "10-Liminal").mkdir()
    folder = vault / "10-Liminal" / "Unnamed"
    folder.symlink_to(outside, target_is_directory=True)

    assert _admitted_liminal_notes(folder, _ALL) == []


def test_an_alias_between_liminal_subfolders_is_admitted_by_both(vault: Path) -> None:
    """The two readers judge one root, so they cannot disagree about it."""
    real = _write(vault / "10-Liminal" / "Compost" / "n.md", _fragment("frag-n"))
    folder = vault / "10-Liminal" / "Unnamed"
    folder.mkdir()
    (folder / "alias.md").symlink_to(real)

    snapshot = _load_mining_snapshot(vault, privacy_override=_ALL)

    assert len(snapshot.liminal_fragments) == 2
    assert [stem for stem, _tier in _admitted_liminal_notes(folder, _ALL)] == ["alias"]


def test_planted_threads_eddies_and_synchronicities_are_not_mined(vault: Path) -> None:
    """The remaining loaders of the mining snapshot refuse a link too."""
    _plant(vault, "02-Threads/t.md", Thread(id="thread-x", title=_CANARY))
    _plant(vault, "03-Eddies/e.md", Eddy(id="eddy-x", title=_CANARY))
    outside = vault.parent / "outside" / "sync.md"
    outside.write_text(
        "---\ntype: synchronicity\nid: sync-x\nfragment_a_id: frag-real\n"
        "fragment_b_id: frag-other\nsimilarity: 0.9\ntime_gap_days: 3\n---\n",
        encoding="utf-8",
    )
    folder = vault / "10-Liminal" / "Synchronicities"
    folder.mkdir(parents=True)
    (folder / "s.md").symlink_to(outside)

    snapshot = _load_mining_snapshot(vault, privacy_override=_ALL)
    state = _load_vault_state(vault, _ALL)

    assert (snapshot.threads, snapshot.eddies, snapshot.synchronicities) == ((), (), ())
    assert (state.threads, state.eddies, state.synchronicities) == ([], [], [])


def test_a_linked_essay_still_suppresses_and_is_held_at_intimate(vault: Path) -> None:
    """Dropping it would suggest *more*, so it stays and goes nowhere cloudy."""
    _write(
        vault / "02-Threads" / "t.md",
        Thread(id="thread-x", title="On rivers", fragment_count=99),
    )
    _write(vault / "01-Fragments" / "m.md", _fragment("frag-m"))
    essay = vault.parent / "outside" / "essay.md"
    essay.parent.mkdir()
    essay.write_text(
        "---\ntitle: On rivers\nprivacy_tier: open\n---\n", encoding="utf-8"
    )
    link = vault / "09-Reference" / "Published-Essays" / "essay.md"
    link.parent.mkdir(parents=True)
    embedded: list[tuple[str, object]] = []

    def _embed(items: Sequence[tuple[str, object]]) -> list[list[float] | None]:
        """Record what was sent and call every title the same."""
        embedded.extend(items)
        return [[1.0, 0.0] for _item in items]

    miner = IdeaMiner(
        similarity=MiningSimilarity(embed=_embed, threshold=0.9), privacy_override=_ALL
    )
    assert len(miner.mine_thread_terminus(vault)) == 1
    link.symlink_to(essay)

    assert miner.mine_thread_terminus(vault) == []
    essays = _load_mining_snapshot(vault).published_essays
    assert essays == (("On rivers", PrivacyTier.INTIMATE),)
    assert ("On rivers", PrivacyTier.INTIMATE) in embedded


# ---- The state report ----


def test_a_refused_fragment_never_lowers_an_eddys_tier(vault: Path) -> None:
    """Its evidence is missing, so no title is vouched for below intimate.

    The refused note is the eddy's one ``intimate`` member. Judged on the
    member that is left, the eddy would read as ``open`` and its title would
    be rendered at a ceiling that used to withhold it.
    """
    title = "A private matter"
    _write(vault / "03-Eddies" / "e.md", Eddy(id="eddy-x", title=title))
    _write(
        vault / "01-Fragments" / "Notes" / "open.md",
        _fragment("frag-open", eddies=[f"[[{title}]]"]),
    )
    assert [e.title for e in _load_vault_state(vault, _OPEN).eddies] == [title]
    _plant(
        vault,
        "01-Fragments/Notes/planted.md",
        _fragment("frag-i", tier=PrivacyTier.INTIMATE, eddies=[f"[[{title}]]"]),
    )

    narrow = _load_vault_state(vault, _OPEN)

    assert narrow.eddies == []
    assert title not in StateReportGenerator(vault, override=_OPEN).render()
    assert [e.title for e in _load_vault_state(vault, _ALL).eddies] == [title]


def test_the_skill_tree_agrees_with_the_state_report(vault: Path) -> None:
    """A skill's filename is its eddy's title, so the same rule binds it."""
    title = "A private matter"
    _write(vault / "03-Eddies" / "e.md", Eddy(id="eddy-x", title=title))
    _write(
        vault / "01-Fragments" / "Notes" / "open.md",
        _fragment("frag-open", eddies=[f"[[{title}]]"]),
    )
    _plant(vault, "03-Eddies/planted.md", Eddy(id="eddy-p", title=_CANARY))
    before = _load_vault_snapshot(vault, allow_intimate=True, override=_OPEN)
    assert [eddy.title for eddy in before.eddies] == [title]
    _plant(
        vault,
        "01-Fragments/Notes/planted.md",
        _fragment("frag-i", tier=PrivacyTier.INTIMATE, eddies=[f"[[{title}]]"]),
    )

    narrow = _load_vault_snapshot(vault, allow_intimate=True, override=_OPEN)
    full = _load_vault_snapshot(vault, allow_intimate=True, override=_ALL)

    assert narrow.eddies == ()
    assert [eddy.title for eddy in full.eddies] == [title]
    assert "frag-i" not in [fragment.id for fragment, _body in full.fragments]


def test_a_refused_fragment_is_counted_by_no_section(vault: Path) -> None:
    """The listing and the wavelength snapshot read the same fragments.

    The artifact is stamped with the tiers the listing admitted, so a third
    walk still counting the planted note would describe content the stamp does
    not cover.
    """
    _plant(
        vault,
        "01-Fragments/Notes/planted.md",
        _fragment("frag-planted", tier=PrivacyTier.INTIMATE),
    )

    listed = [fragment.id for fragment in _load_vault_state(vault, _ALL).fragments]
    counted = [fragment.id for fragment in load_fragments_from_vault(vault)]

    assert listed == counted == ["frag-real"]


def test_the_report_is_unchanged_by_an_ordinary_vault(vault: Path) -> None:
    """With nothing planted, the ceiling and tiers behave as before."""
    report = StateReportGenerator(vault, today=date(2026, 3, 2), override=_OPEN)

    assert [f.id for f in _load_vault_state(vault, _OPEN).fragments] == ["frag-real"]
    assert report.render()
