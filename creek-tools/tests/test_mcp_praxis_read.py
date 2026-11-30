"""``creek.praxis.read``: list and read the vault's ``04-Praxis`` pages (#2183).

A page is admitted only when its own ``privacy_tier`` stamp **and** every
fragment it was derived from are admitted under the caller's ceiling
(provenance authorizes). Each page reports how it was derived: ``model`` only
for a page the writer stamped ``derived_by: model``, ``keyword`` for anything
else, including every page written before the stamp existed.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

import pytest

from creek.classify.praxis_writer import write_praxis_pages
from creek.models import (
    Authorship,
    Fragment,
    FragmentSource,
    PraxisPotential,
    PraxisType,
    PrivacyTier,
    SourcePlatform,
)
from creek_mcp.praxis_pages import MAX_LISTED, MAX_PAGE_BYTES
from creek_mcp.read_gate import GENERIC_ABOVE_CEILING_REASON
from creek_mcp.tier_ceiling import TierCeiling
from creek_mcp.tools.praxis_read import PATH_REASON, TOOL_NAME, praxis_read_tool
from tests.helpers import write_fragment_file

if TYPE_CHECKING:
    from pathlib import Path

_HABIT_BODY = "From now on, I'm committing to a 10-minute morning sit. Daily."
_COMMIT_BODY = "This season I keep the Sunday letter to my brother."
_INSIGHT_BODY = "When I am tired, I mistake fatigue for failure."
_INTIMATE_BODY = "INTIMATE-CANARY: what I promised in the dark."


def _source(
    vault: Path,
    frag_id: str,
    *,
    title: str,
    body: str,
    praxis_type: PraxisType = PraxisType.HABIT,
    tier: PrivacyTier = PrivacyTier.OPEN,
) -> Path:
    """Write one explicit, model-typed source fragment into a scaffolded vault."""
    (vault / "00-Creek-Meta").mkdir(parents=True, exist_ok=True)
    fragment = Fragment(
        id=frag_id,
        title=title,
        source=FragmentSource(platform=SourcePlatform.JOURNAL, author=Authorship.SELF),
        praxis_potential=PraxisPotential.EXPLICIT,
        praxis_type=praxis_type,
        privacy_tier=tier,
    )
    return write_fragment_file(vault=vault, fragment=fragment, body=body)


def _three_cadences(vault: Path) -> None:
    """One model-written page per cadence, every source ``open``."""
    _source(vault, "frag-sit", title="Morning sit", body=_HABIT_BODY)
    _source(
        vault,
        "frag-letter",
        title="Sunday letter",
        body=_COMMIT_BODY,
        praxis_type=PraxisType.COMMITMENT,
    )
    _source(
        vault,
        "frag-tired",
        title="Tired",
        body=_INSIGHT_BODY,
        praxis_type=PraxisType.INSIGHT,
    )
    assert write_praxis_pages(vault).written == 3


def _page(
    vault: Path,
    rel: str,
    *,
    sources: str = "[frag-sit]",
    tier: str | None = "open",
    derived_by: str | None = None,
    praxis_type: str = "habit",
    status: str = "proposed",
    title: str = "A hand page",
    page_id: str | None = "praxis-hand",
    body: str = "Hand-written body.\n",
) -> Path:
    """Write a hand-made praxis page, as a pre-stamp writer or an owner would."""
    lines = ["---", "type: praxis", f"title: {title}"]
    if page_id is not None:
        lines.append(f"id: {page_id}")
    lines += [
        f"praxis_type: {praxis_type}",
        f"status: {status}",
        f"derived_from: {sources}",
    ]
    if tier is not None:
        lines.append(f"privacy_tier: {tier}")
    if derived_by is not None:
        lines.append(f"derived_by: {derived_by}")
    lines += ["---", body]
    target = vault / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("\n".join(lines), encoding="utf-8")
    return target


def _listing(vault: Path, ceiling: TierCeiling = TierCeiling.OPEN) -> dict[str, Any]:
    """List the vault's praxis at *ceiling*."""
    return praxis_read_tool(vault_path=vault, privacy_tier_ceiling=ceiling)


def _paths(result: dict[str, Any]) -> list[str]:
    """Return the listed page paths."""
    return [page["path"] for page in result["pages"]]


# --- listing ------------------------------------------------------------------


def test_lists_one_page_per_cadence_in_cadence_order(tmp_path: Path) -> None:
    """Daily, Seasonal, Situational; each with its fields, sources and derivation."""
    _three_cadences(tmp_path)

    result = _listing(tmp_path)

    assert result["status"] == "ok"
    assert result["tool"] == TOOL_NAME
    assert result["tier_ceiling"] == "open"
    assert result["keyword_derived"] == 0
    assert [page["cadence"] for page in result["pages"]] == [
        "Daily",
        "Seasonal",
        "Situational",
    ]
    daily = result["pages"][0]
    assert daily == {
        "path": "04-Praxis/Daily/" + daily["path"].rsplit("/", 1)[1],
        "cadence": "Daily",
        "praxis_type": "habit",
        "status": "proposed",
        "title": "From now on, I'm committing to a 10-minute morning sit.",
        "excerpt": daily["excerpt"],
        "sources": [{"id": "frag-sit", "title": "Morning sit"}],
        "derivation": {"potential": "model", "cadence": "model"},
    }
    assert daily["excerpt"]
    assert "markdown" not in daily


def test_an_empty_vault_lists_empty(tmp_path: Path) -> None:
    """No ``04-Praxis`` at all is an empty listing, not an error."""
    result = _listing(tmp_path)

    assert result == {
        "status": "empty",
        "tool": TOOL_NAME,
        "tier_ceiling": "open",
        "keyword_derived": 0,
        "pages": [],
    }


def test_pages_in_one_cadence_order_by_title(tmp_path: Path) -> None:
    """Within a cadence, title order, whatever the file names."""
    _source(tmp_path, "frag-sit", title="Morning sit", body=_HABIT_BODY)
    _page(tmp_path, "04-Praxis/Daily/a.md", title="Zebra", page_id="praxis-z")
    _page(tmp_path, "04-Praxis/Daily/b.md", title="Apple", page_id="praxis-a")

    assert [page["title"] for page in _listing(tmp_path)["pages"]] == [
        "Apple",
        "Zebra",
    ]


def test_the_listing_is_capped(tmp_path: Path) -> None:
    """At most :data:`MAX_LISTED` pages come back."""
    _source(tmp_path, "frag-sit", title="Morning sit", body=_HABIT_BODY)
    for index in range(MAX_LISTED + 1):
        _page(
            tmp_path,
            f"04-Praxis/Daily/p{index:03d}.md",
            title=f"Page {index:03d}",
            page_id=f"praxis-{index}",
        )

    result = _listing(tmp_path)

    assert len(result["pages"]) == MAX_LISTED
    assert result["keyword_derived"] == MAX_LISTED


def test_an_intimate_sourced_page_is_absent_and_refused_like_a_missing_one(
    tmp_path: Path,
) -> None:
    """Provenance authorizes: one intimate source withholds the page."""
    _three_cadences(tmp_path)
    _source(
        tmp_path,
        "frag-dark",
        title="Dark",
        body=_INTIMATE_BODY,
        praxis_type=PraxisType.INSIGHT,
        tier=PrivacyTier.INTIMATE,
    )
    write_praxis_pages(tmp_path)
    (intimate,) = (
        page
        for page in (tmp_path / "04-Praxis" / "Situational").glob("*.md")
        if "frag-dark" in page.read_text(encoding="utf-8")
    )
    rel = f"04-Praxis/Situational/{intimate.name}"

    listed = _listing(tmp_path, TierCeiling.PERSONAL)
    read = praxis_read_tool(
        vault_path=tmp_path, path=rel, privacy_tier_ceiling=TierCeiling.PERSONAL
    )
    missing = praxis_read_tool(
        vault_path=tmp_path,
        path="04-Praxis/Situational/no-such.md",
        privacy_tier_ceiling=TierCeiling.PERSONAL,
    )

    assert rel not in _paths(listed)
    assert len(listed["pages"]) == 3
    assert read == missing
    assert read["reason"] == GENERIC_ABOVE_CEILING_REASON
    assert "INTIMATE-CANARY" not in json.dumps([listed, read])


def test_an_intimate_page_is_served_at_the_all_ceiling(tmp_path: Path) -> None:
    """The ceiling, not the tool, decides: ``all`` admits intimate."""
    _source(
        tmp_path,
        "frag-dark",
        title="Dark",
        body=_INTIMATE_BODY,
        tier=PrivacyTier.INTIMATE,
    )
    write_praxis_pages(tmp_path)

    assert len(_listing(tmp_path, TierCeiling.ALL)["pages"]) == 1


def test_a_page_stamped_above_the_ceiling_is_withheld(tmp_path: Path) -> None:
    """The page's own stamp gates too, even over open sources."""
    _source(tmp_path, "frag-sit", title="Morning sit", body=_HABIT_BODY)
    _page(tmp_path, "04-Praxis/Daily/stamped.md", tier="personal")
    _page(tmp_path, "04-Praxis/Daily/unstamped.md", tier=None, page_id="praxis-u")

    assert _listing(tmp_path)["pages"] == []
    assert len(_listing(tmp_path, TierCeiling.PERSONAL)["pages"]) == 1
    assert len(_listing(tmp_path, TierCeiling.ALL)["pages"]) == 2


@pytest.mark.parametrize(
    "sources",
    ["[frag-sit, frag-gone]", "[]", "frag-sit", "[frag-sit, 7]"],
)
def test_a_page_whose_provenance_cannot_be_enumerated_is_withheld(
    tmp_path: Path, sources: str
) -> None:
    """A missing source, no sources, or a malformed list is opaque."""
    _source(tmp_path, "frag-sit", title="Morning sit", body=_HABIT_BODY)
    rel = "04-Praxis/Daily/opaque.md"
    _page(tmp_path, rel, sources=sources)

    read = praxis_read_tool(
        vault_path=tmp_path, path=rel, privacy_tier_ceiling=TierCeiling.ALL
    )

    assert _listing(tmp_path, TierCeiling.ALL)["pages"] == []
    assert read["reason"] == GENERIC_ABOVE_CEILING_REASON


@pytest.mark.parametrize(
    "kwargs",
    [
        {"praxis_type": "ritual"},
        {"status": "abandoned"},
        {"page_id": None},
        {"page_id": "''"},
    ],
)
def test_an_off_vocabulary_or_unidentified_page_is_withheld(
    tmp_path: Path, kwargs: dict[str, Any]
) -> None:
    """Hand-edited vocabulary or a page with no id never reaches the contract."""
    _source(tmp_path, "frag-sit", title="Morning sit", body=_HABIT_BODY)
    _page(tmp_path, "04-Praxis/Daily/odd.md", **kwargs)

    assert _listing(tmp_path, TierCeiling.ALL)["pages"] == []


def test_unparsable_frontmatter_is_withheld(tmp_path: Path) -> None:
    """A page the YAML parser rejects is opaque, never a crash."""
    target = tmp_path / "04-Praxis" / "Daily" / "bad.md"
    target.parent.mkdir(parents=True)
    target.write_text("---\ntitle: [unclosed\n---\nBody\n", encoding="utf-8")

    assert _listing(tmp_path, TierCeiling.ALL)["pages"] == []
    read = praxis_read_tool(
        vault_path=tmp_path,
        path="04-Praxis/Daily/bad.md",
        privacy_tier_ceiling=TierCeiling.ALL,
    )
    assert read["reason"] == GENERIC_ABOVE_CEILING_REASON


def test_an_oversized_page_is_withheld(tmp_path: Path) -> None:
    """A page larger than :data:`MAX_PAGE_BYTES` is never read whole."""
    _source(tmp_path, "frag-sit", title="Morning sit", body=_HABIT_BODY)
    _page(tmp_path, "04-Praxis/Daily/big.md", body="x" * (MAX_PAGE_BYTES + 1))

    assert _listing(tmp_path, TierCeiling.ALL)["pages"] == []


def test_files_outside_the_three_cadence_folders_are_not_listed(
    tmp_path: Path,
) -> None:
    """Only ``.md`` files directly inside Daily, Seasonal or Situational."""
    _source(tmp_path, "frag-sit", title="Morning sit", body=_HABIT_BODY)
    _page(tmp_path, "04-Praxis/loose.md", page_id="praxis-1")
    _page(tmp_path, "04-Praxis/Archive/old.md", page_id="praxis-2")
    _page(tmp_path, "04-Praxis/Daily/Nested/deep.md", page_id="praxis-3")
    _page(tmp_path, "04-Praxis/Daily/.hidden.md", page_id="praxis-4")
    _page(tmp_path, "04-Praxis/Daily/notes.txt", page_id="praxis-5")

    assert _listing(tmp_path, TierCeiling.ALL)["pages"] == []


# --- derivation -------------------------------------------------------------


@pytest.mark.parametrize(
    ("derived_by", "expected"),
    [
        (None, {"potential": "keyword", "cadence": "keyword"}),
        ("model", {"potential": "model", "cadence": "model"}),
        ("keyword", {"potential": "keyword", "cadence": "keyword"}),
        ("Model", {"potential": "keyword", "cadence": "keyword"}),
        ("[model]", {"potential": "keyword", "cadence": "keyword"}),
    ],
)
def test_derivation_is_model_only_for_the_exact_writer_stamp(
    tmp_path: Path, derived_by: str | None, expected: dict[str, str]
) -> None:
    """Unstamped (pre-#2183) and any other stamp read as keyword."""
    _source(tmp_path, "frag-sit", title="Morning sit", body=_HABIT_BODY)
    _page(tmp_path, "04-Praxis/Daily/p.md", derived_by=derived_by)

    result = _listing(tmp_path)

    assert result["pages"][0]["derivation"] == expected
    assert result["keyword_derived"] == (0 if expected["potential"] == "model" else 1)


@pytest.mark.parametrize(
    ("folder", "praxis_type"),
    [("Seasonal", "habit"), ("Daily", "practice")],
)
def test_a_cadence_the_model_did_not_choose_reads_as_keyword(
    tmp_path: Path, folder: str, praxis_type: str
) -> None:
    """A model page the owner moved, or retyped off the model's vocabulary.

    The verdict is still the model's, but the folder is no longer the one
    the model's type put it in, so the cadence is not reported as the model's.
    """
    _source(tmp_path, "frag-sit", title="Morning sit", body=_HABIT_BODY)
    _page(
        tmp_path,
        f"04-Praxis/{folder}/moved.md",
        derived_by="model",
        praxis_type=praxis_type,
    )

    (page,) = _listing(tmp_path)["pages"]

    assert page["cadence"] == folder
    assert page["derivation"] == {"potential": "model", "cadence": "keyword"}


# --- read -------------------------------------------------------------------


def test_reads_one_page_with_its_body_and_no_frontmatter(tmp_path: Path) -> None:
    """The listing fields plus the body; no tier, no provenance keys."""
    _three_cadences(tmp_path)
    listed = _listing(tmp_path)["pages"][1]

    result = praxis_read_tool(vault_path=tmp_path, path=listed["path"])

    assert result["status"] == "ok"
    assert result["tool"] == TOOL_NAME
    assert result["tier_ceiling"] == "open"
    page = result["page"]
    assert set(result) == {"status", "tool", "tier_ceiling", "page"}
    assert {key: page[key] for key in listed} == listed
    assert set(page) == {*listed, "markdown"}
    assert page["markdown"].startswith("Praxis `This season I keep")
    assert "privacy_tier" not in page["markdown"]
    assert "derived_from" not in page["markdown"]


def test_no_source_body_text_is_returned(tmp_path: Path) -> None:
    """Sources are ids and titles only, never the fragment's words."""
    _source(tmp_path, "frag-sit", title="Morning sit", body="SOURCE-ONLY-WORDS here.")
    _page(tmp_path, "04-Praxis/Daily/p.md", body="Page body.\n")

    result = praxis_read_tool(vault_path=tmp_path, path="04-Praxis/Daily/p.md")

    assert result["page"]["markdown"] == "Page body."
    assert "SOURCE-ONLY-WORDS" not in json.dumps(result)


@pytest.mark.parametrize(
    "path",
    [
        "04-Praxis/Daily/../Daily/p.md",
        "/04-Praxis/Daily/p.md",
        "04-Praxis\\Daily\\p.md",
        "04-Praxis/Archive/p.md",
        "07-Voice/Drafts/p.md",
        "04-Praxis/Daily/p.txt",
        "04-Praxis/Daily/.p.md",
        "04-Praxis/p.md",
        "04-Praxis/Daily/Nested/p.md",
        "",
        "04-Praxis/Daily/" + "p" * 600 + ".md",
    ],
)
def test_a_malformed_path_gets_one_fixed_reason(tmp_path: Path, path: str) -> None:
    """Path shape is checked before the filesystem is touched."""
    result = praxis_read_tool(
        vault_path=tmp_path, path=path, privacy_tier_ceiling=TierCeiling.ALL
    )

    assert result["status"] == "refused"
    assert result["reason"] == PATH_REASON


def test_a_symlinked_page_is_refused_like_a_missing_one(tmp_path: Path) -> None:
    """A link in a cadence folder is treated as absent, even to an open page."""
    _source(tmp_path, "frag-sit", title="Morning sit", body=_HABIT_BODY)
    real = _page(tmp_path, "04-Praxis/Situational/real.md", body="LINKED-BODY\n")
    link = tmp_path / "04-Praxis" / "Daily" / "link.md"
    link.parent.mkdir(parents=True)
    link.symlink_to(real)

    read = praxis_read_tool(
        vault_path=tmp_path,
        path="04-Praxis/Daily/link.md",
        privacy_tier_ceiling=TierCeiling.ALL,
    )

    assert read["reason"] == GENERIC_ABOVE_CEILING_REASON
    assert "LINKED-BODY" not in json.dumps(read)
    assert _paths(_listing(tmp_path, TierCeiling.ALL)) == [
        "04-Praxis/Situational/real.md"
    ]


def test_a_symlinked_cadence_folder_is_not_followed(tmp_path: Path) -> None:
    """``04-Praxis/Daily`` pointing outside the vault reads nothing."""
    outside = tmp_path / "outside"
    vault = tmp_path / "vault"
    _source(vault, "frag-sit", title="Morning sit", body=_HABIT_BODY)
    _page(outside, "p.md", body="OUTSIDE\n")
    (vault / "04-Praxis").mkdir()
    (vault / "04-Praxis" / "Daily").symlink_to(outside)

    read = praxis_read_tool(
        vault_path=vault,
        path="04-Praxis/Daily/p.md",
        privacy_tier_ceiling=TierCeiling.ALL,
    )

    assert read["reason"] == GENERIC_ABOVE_CEILING_REASON
    assert _listing(vault, TierCeiling.ALL)["pages"] == []


def test_the_audit_entry_records_has_path_only(tmp_path: Path) -> None:
    """The trail says a path was asked for, never which one."""
    _three_cadences(tmp_path)

    praxis_read_tool(vault_path=tmp_path, path="04-Praxis/Daily/probe-target.md")
    _listing(tmp_path)

    lines = (tmp_path / "00-Creek-Meta" / "audit" / "mcp.jsonl").read_text()
    entries = [json.loads(line) for line in lines.splitlines()]
    mine = [entry for entry in entries if entry["tool"] == TOOL_NAME]
    assert [entry["args_summary"] for entry in mine] == [
        {"has_path": True},
        {"has_path": False},
    ]
    assert "probe-target" not in lines
