"""Superseded eddy and thread pages are archived, never deleted (#1381).

A cluster's id is a hash of its members, so one new member mints a new page and
leaves the old one behind. These tests grow a real vault through
:func:`~creek.link.link_engine.run_link` and pin what
:func:`~creek.link.superseded.archive_superseded_pages` does with what is left:

* only an uncited page with a membership-hash id is a candidate;
* a page the owner edited, or whose origin cannot be proven, stays and is
  reported;
* a dry run moves nothing, and no reader sees an archived page as live;
* an erasure reaches an archived page as it reaches a live one.
"""

from __future__ import annotations

import json
from datetime import timedelta
from typing import TYPE_CHECKING, Final

import frontmatter
import pytest
from rich.console import Console
from typer.testing import CliRunner

from creek.audit import AuditLog
from creek.classify.privacy_filter import PrivacyTierOverride
from creek.clean.hygiene import OrphanScanner
from creek.cli import app
from creek.config import CreekConfig
from creek.generate.indexes import EDDY_MAP_TYPE
from creek.generate.mining import _load_liminal_fragments
from creek.link import link_engine
from creek.link.cluster_names import existing_pages
from creek.link.link_engine import run_link
from creek.link.superseded import archive_superseded_pages
from creek.models import Eddy, Fragment, FragmentSource, PrivacyTier, SourcePlatform
from creek.pipeline import Pipeline
from creek.purge.engine import VAULT_PURGE_CONFIRMATION, PurgeEngine
from creek.redact.cli_commands import run_apply
from creek.time import now_la
from creek.vault.links import build_link_index, iter_link_sources
from creek.vault.page_digest import DIGEST_KEY, is_untouched
from creek.vault.writer import INDEX_FILENAME, VaultWriter
from tests.canned_model import CannedProvider, install_canned_provider
from tests.helpers import write_fragment_file

if TYPE_CHECKING:
    from pathlib import Path

ARCHIVE: Final[str] = "00-Creek-Meta/Archive"
FOLDERS: Final[dict[str, str]] = {"eddies": "03-Eddies", "threads": "02-Threads"}
KINDS = pytest.mark.parametrize("method", ["eddies", "threads"])


def _one_topic(
    *, fragments: list[Fragment], **_kwargs: object
) -> link_engine.EmbeddingPass:
    """Every fragment gets the same vector, so they form one cluster."""
    return link_engine.EmbeddingPass(
        vectors={fragment.id: [1.0, 0.0, 0.0] for fragment in fragments},
        computed=0,
        reused=0,
        persisted=0,
    )


@pytest.fixture(autouse=True)
def _vectors(monkeypatch: pytest.MonkeyPatch) -> None:
    """Deterministic vectors for every link pass in this module."""
    monkeypatch.setattr(link_engine, "_load_or_compute_embeddings", _one_topic)


def _add(vault: Path, index: int, tier: PrivacyTier = PrivacyTier.OPEN) -> Path:
    """Write one fragment close in time to the others."""
    return write_fragment_file(
        vault=vault,
        fragment=Fragment(
            id=f"frag-old0000{index:03d}",
            title=f"Note {index}",
            source=FragmentSource(platform=SourcePlatform.MARKDOWN),
            authored_at=now_la() - timedelta(days=1 + index),
            privacy_tier=tier,
        ),
        body=f"body {index}",
    )


@pytest.fixture
def vault(tmp_path: Path) -> Path:
    """A marked vault holding one cluster's worth of fragments."""
    root = tmp_path / "vault"
    marker = root / "00-Creek-Meta" / "creek_config.yaml"
    marker.parent.mkdir(parents=True)
    marker.write_text("vault_path: .\n", encoding="utf-8")
    for index in range(5):
        _add(root, index)
    return root


def _link(vault: Path, method: str) -> None:
    """Run one link stage with no model, so titles are placeholders."""
    run_link(vault_path=vault, config=CreekConfig(), method=method, rebuild=False)


def _pages(vault: Path, folder: str) -> list[Path]:
    """The markdown files under one vault folder."""
    return sorted((vault / folder).rglob("*.md"))


def _supersede(vault: Path, method: str) -> Path:
    """Link, grow the corpus by one fragment, link again; return the old page."""
    _link(vault, method)
    [old] = _pages(vault, FOLDERS[method])
    _add(vault, 5)
    _link(vault, method)
    assert len(_pages(vault, FOLDERS[method])) == 2
    return old


def _archived(vault: Path, page: Path) -> Path:
    """Where *page* lands: its own vault path, under the archive."""
    return vault / ARCHIVE / page.relative_to(vault)


def _links(vault: Path, field: str) -> list[list[str]]:
    """Every fragment's list *field*."""
    return [
        list(frontmatter.load(path).metadata[field])
        for path in _pages(vault, "01-Fragments")
    ]


def _write_page(path: Path, body: str = "", **meta: object) -> Path:
    """Write a page by hand, as an owner would."""
    path.parent.mkdir(parents=True, exist_ok=True)
    text = frontmatter.dumps(frontmatter.Post(content=body, **meta))
    path.write_text(text, encoding="utf-8")
    return path


# ---- What is superseded ----


@KINDS
def test_growth_supersedes_the_old_page_and_not_a_hand_written_one(
    vault: Path, method: str
) -> None:
    """One more fragment: the old page is found, the page beside it is not."""
    old = _supersede(vault, method)
    hand = _write_page(old.parent / "Mine.md", "my words", id="mine", title="Mine")

    report = archive_superseded_pages(vault, apply=False)

    assert report.archived == [old.relative_to(vault).as_posix()]
    assert report.edited == []
    assert report.unproven == []
    assert old.exists()
    assert hand.exists()
    assert not (vault / ARCHIVE).exists()


@KINDS
def test_the_members_cite_only_the_page_that_replaced_the_old_one(
    vault: Path, method: str
) -> None:
    """The old link goes once every fragment citing it has the new one."""
    old = _supersede(vault, method)
    [new] = [page for page in _pages(vault, FOLDERS[method]) if page != old]

    title = frontmatter.load(new)["title"]
    assert _links(vault, method) == [[f"[[{title}]]"]] * 6


def test_a_fragment_left_out_of_the_new_cluster_keeps_every_link(vault: Path) -> None:
    """A page one fragment still needs is not superseded, so no link moves.

    Taking the link from the members alone would leave one fragment vouching
    for the old title, and an ``open`` one would lower that title's tier.
    """
    _link(vault, "threads")
    [old] = _pages(vault, "02-Threads")
    link = f"[[{frontmatter.load(old)['title']}]]"
    outside = _add(vault, 400)
    post = frontmatter.load(outside)
    post["threads"] = [link]
    outside.write_text(frontmatter.dumps(post), encoding="utf-8")
    _add(vault, 5)

    _link(vault, "threads")

    assert len(_pages(vault, "02-Threads")) == 2
    assert all(link in links for links in _links(vault, "threads")[:5])
    assert archive_superseded_pages(vault, apply=False).archived == []


def test_the_most_private_citer_lets_go_last(
    vault: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pass stopped half-way leaves the old title at its own tier."""
    _add(vault, 2, PrivacyTier.INTIMATE)
    _link(vault, "threads")
    [old] = _pages(vault, "02-Threads")
    link = f"[[{frontmatter.load(old)['title']}]]"
    _add(vault, 5)
    drop = link_engine._drop_link
    calls: list[str] = []

    def _stops_after_two(path: Path, fragment_id: str, *args: object) -> bool:
        calls.append(fragment_id)
        return len(calls) <= 2 and drop(path, fragment_id, *args)

    monkeypatch.setattr(link_engine, "_drop_link", _stops_after_two)
    _link(vault, "threads")

    citing = [
        frontmatter.load(path)["privacy_tier"]
        for path in _pages(vault, "01-Fragments")
        if link in frontmatter.load(path)["threads"]
    ]
    assert len(calls) == 3
    assert "intimate" in citing
    monkeypatch.undo()
    monkeypatch.setattr(link_engine, "_load_or_compute_embeddings", _one_topic)
    _link(vault, "threads")
    assert archive_superseded_pages(vault, apply=False).archived != []


def test_the_most_private_member_cites_a_new_page_first(
    vault: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The new title has its full tier from its first citation on."""
    _add(vault, 3, PrivacyTier.INTIMATE)
    rewrite = link_engine._rewrite_member
    order: list[str] = []

    def _record(after: Fragment, seen: link_engine._Seen | None, field: str) -> int:
        order.append(str(after.privacy_tier))
        return rewrite(after, seen, field)

    monkeypatch.setattr(link_engine, "_rewrite_member", _record)
    _link(vault, "threads")

    assert order == ["intimate", "open", "open", "open", "open"]


def test_a_member_whose_file_lost_the_new_link_keeps_the_old_one(vault: Path) -> None:
    """The old link is only ever swapped for a new one, never just dropped."""
    note = _pages(vault, "01-Fragments")[0]
    post = frontmatter.load(note)
    post["eddies"] = ["[[Old]]"]
    note.write_text(frontmatter.dumps(post), encoding="utf-8")

    dropped = link_engine._drop_link(note, post["id"], "[[Old]]", {"[[New]]"}, "eddies")

    assert dropped is False
    assert frontmatter.load(note)["eddies"] == ["[[Old]]"]


def test_a_gone_member_stops_the_drop(tmp_path: Path) -> None:
    """A fragment that cannot be read is not taken as letting go."""
    gone = tmp_path / "gone.md"
    assert link_engine._drop_link(gone, "frag-x", "[[Old]]", set(), "eddies") is False


@pytest.mark.parametrize(
    "citation",
    [
        {"eddies": ["[[{title}]]"]},
        {"eddies": "[[{title}|shown]]"},
        {"eddies": ["[[{stem}]]"]},
        {"body": "see [[{title}#Part]]"},
    ],
)
def test_a_page_any_fragment_cites_is_never_a_candidate(
    vault: Path, citation: dict[str, object]
) -> None:
    """Every way a fragment can name a page protects it, in any corpus folder."""
    old = _supersede(vault, "eddies")
    names = {"title": frontmatter.load(old)["title"], "stem": old.stem}
    meta = json.loads(
        json.dumps(citation)
        .replace("{title}", names["title"])
        .replace("{stem}", names["stem"])
    )
    body = meta.pop("body", "")
    _write_page(vault / "09-Reference" / "Cites.md", body, id="r", **meta)

    assert archive_superseded_pages(vault, apply=True).archived == []
    assert old.exists()


def test_index_notes_and_other_ids_are_never_candidates(vault: Path) -> None:
    """The generated indexes, compiled pages and odd ids are left out."""
    for name, meta in {
        "03-Eddies/Eddy-Map.md": {"type": EDDY_MAP_TYPE, "id": "eddy-0a1b2c3d"},
        "02-Threads/Thread-Index.md": {"id": "thread-0a1b2c3d"},
        "02-Threads/Active/Compiled.md": {"type": "compiled_page", "target_id": "x"},
        "03-Eddies/Named.md": {"id": "eddy-harbour"},
        "03-Eddies/Longer.md": {"id": "eddy-0a1b2c3d4e"},
        "03-Eddies/Wrong-Kind.md": {"id": "thread-0a1b2c3d"},
        "03-Eddies/Numeric.md": {"id": 12345678},
        "02-Threads/Notes/Elsewhere.md": {"id": "thread-0a1b2c3d"},
    }.items():
        _write_page(vault / name, title="T", **meta)

    report = archive_superseded_pages(vault, apply=True)

    assert (report.archived, report.edited, report.unproven) == ([], [], [])


def test_an_unreadable_fragment_stops_every_move(vault: Path) -> None:
    """What it cites is unknown, so no page can be shown to be uncited."""
    old = _supersede(vault, "eddies")
    broken = vault / "01-Fragments" / "Notes" / "broken.md"
    broken.write_text("---\neddies: [unclosed\n---\n", encoding="utf-8")

    report = archive_superseded_pages(vault, apply=True)

    assert report.unreadable == 1
    assert report.archived == []
    assert old.exists()


def test_a_corpus_folder_linked_out_of_the_vault_stops_every_move(
    vault: Path, tmp_path: Path
) -> None:
    """The fragments in it are not read, so what they cite is unknown too."""
    _supersede(vault, "eddies")
    (tmp_path / "elsewhere").mkdir()
    (vault / "11-Other-Authors").symlink_to(tmp_path / "elsewhere")

    report = archive_superseded_pages(vault, apply=True)

    assert (report.unreadable, report.archived) == (1, [])


def test_a_page_reached_through_a_link_is_left_alone(
    vault: Path, tmp_path: Path
) -> None:
    """A symlinked page or folder is not Creek's to move."""
    old = _supersede(vault, "eddies")
    outside = tmp_path / "outside"
    outside.mkdir()
    target = outside / "page.md"
    old.rename(target)
    old.symlink_to(target)
    (vault / "02-Threads").mkdir(exist_ok=True)
    (vault / "02-Threads" / "Active").symlink_to(outside)

    assert archive_superseded_pages(vault, apply=True).archived == []
    assert target.exists()


# ---- Edited or not ----


@pytest.mark.parametrize("where", ["body", "header"])
def test_a_page_the_owner_edited_is_left_and_reported(vault: Path, where: str) -> None:
    """One changed byte, in the body or the header, keeps the page in place."""
    old = _supersede(vault, "eddies")
    text = old.read_text(encoding="utf-8")
    edited = f"{text}\nmine\n" if where == "body" else text.replace("tags:", "tags: ")
    assert edited != text
    old.write_text(edited, encoding="utf-8")

    report = archive_superseded_pages(vault, apply=True)

    assert report.edited == [old.relative_to(vault).as_posix()]
    assert report.archived == []
    assert old.read_text(encoding="utf-8") == edited


def test_a_page_with_no_recorded_digest_is_left_and_reported(vault: Path) -> None:
    """A page written before the digest existed cannot be proven unedited."""
    page = _write_page(vault / "03-Eddies" / "Legacy.md", id="eddy-0a1b2c3d", title="L")

    report = archive_superseded_pages(vault, apply=True)

    assert report.unproven == ["03-Eddies/Legacy.md"]
    assert page.exists()


def test_the_digest_survives_a_plain_rewrite_of_the_same_page(vault: Path) -> None:
    """It covers the page's bytes without its own line, wherever that sits."""
    _link(vault, "eddies")
    [page] = _pages(vault, "03-Eddies")
    data = page.read_bytes()

    assert is_untouched(data)
    assert is_untouched(frontmatter.dumps(frontmatter.load(page)).encode())
    assert not is_untouched(data.replace(b"eddy-", b"eddy_"))
    assert not is_untouched(data.replace(DIGEST_KEY.encode(), b"other_key"))


@pytest.mark.parametrize("touched", [False, True])
def test_a_purge_rewrite_is_not_an_owners_edit(vault: Path, touched: bool) -> None:
    """The scrub and the count update keep an untouched page untouched."""
    _link(vault, "eddies")
    [page] = _pages(vault, "03-Eddies")
    member = _pages(vault, "01-Fragments")[0]
    post = frontmatter.load(member)
    page_id = frontmatter.load(page)["id"]
    post["eddies"] = [page_id]
    member.write_text(frontmatter.dumps(post), encoding="utf-8")
    if touched:
        page.write_text(f"{page.read_text()}\nSee {post['id']}.\n", encoding="utf-8")

    result = PurgeEngine(vault).purge_fragment(post["id"])

    assert result.eddies_updated == 1
    assert frontmatter.load(page)["fragment_count"] == 4
    assert is_untouched(page.read_bytes()) is not touched
    # A digest of the page as it was would let a guess at the erased words be
    # checked, so an edited page loses it.
    assert (DIGEST_KEY in page.read_text(encoding="utf-8")) is not touched


def test_a_reserialised_count_is_not_an_owners_edit(vault: Path) -> None:
    """The fallback that rewrites a whole header keeps the digest true too."""
    writer = VaultWriter(vault_path=vault)
    page = writer.write_eddy(Eddy(id="eddy-0a1b2c3d", title="Kiln"))
    engine = PurgeEngine(vault)

    assert engine._reserialise_fragment_count(page, 3)
    assert is_untouched(page.read_bytes())


def test_a_redaction_is_not_an_owners_edit(vault: Path) -> None:
    """``creek redact --apply`` rewrites the page and its digest together."""
    writer = VaultWriter(vault_path=vault)
    secret = "123-45-6789"
    page = writer.write_eddy(
        Eddy(id="eddy-0a1b2c3d", title="Kiln", description=f"ssn {secret}")
    )

    run_apply(
        vault,
        dry_run=False,
        verbose=False,
        assume_yes=True,
        console=Console(quiet=True),
        vault=vault,
    )

    assert secret not in page.read_text(encoding="utf-8")
    assert is_untouched(page.read_bytes())


# ---- The move ----


@KINDS
def test_apply_moves_the_page_byte_for_byte_and_logs_it(
    vault: Path, method: str
) -> None:
    """The page, its id index rows and the provenance log all move together."""
    old = _supersede(vault, method)
    data, page_id = old.read_bytes(), frontmatter.load(old)["id"]

    report = archive_superseded_pages(vault, apply=True)

    moved = _archived(vault, old)
    assert report.archived == [old.relative_to(vault).as_posix()]
    assert not old.exists()
    assert moved.read_bytes() == data
    assert VaultWriter.read_index(moved.parent) == {page_id: moved.name}
    assert page_id not in (old.parent / INDEX_FILENAME).read_text(encoding="utf-8")
    log = vault / "00-Creek-Meta" / "Processing-Log" / "provenance.jsonl"
    last = json.loads(log.read_text(encoding="utf-8").splitlines()[-1])
    assert (last["id"], last["path"]) == (page_id, str(moved))
    AuditLog(log).verify()
    again = archive_superseded_pages(vault, apply=True)
    assert again.archived == []


def test_a_name_already_in_the_archive_is_not_overwritten(vault: Path) -> None:
    """The second page of one name gets a counter suffix."""
    old = _supersede(vault, "eddies")
    taken = _write_page(_archived(vault, old), "kept", id="eddy-ffffffff", title="K")

    archive_superseded_pages(vault, apply=True)

    assert taken.read_text(encoding="utf-8").endswith("kept")
    assert taken.with_name(f"{old.stem}-1.md").exists()


def test_a_page_edited_after_it_was_judged_is_not_moved(vault: Path) -> None:
    """The writer checks the digest again under its own locks."""
    old = _supersede(vault, "eddies")
    page_id = str(frontmatter.load(old)["id"])
    old.write_text(f"{old.read_text()}\nmine\n", encoding="utf-8")

    assert VaultWriter(vault_path=vault).archive_page(old, page_id, "eddy") is None
    assert old.exists()


def test_no_page_waits_uncited_while_the_lock_is_let_go(
    vault: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A run between two batches of a link pass finds only cited pages."""
    monkeypatch.setattr(link_engine, "LINK_REWRITE_BATCH_SIZE", 1)
    base = now_la() - timedelta(days=2000)
    for index in range(10, 13):
        note = _add(vault, index)
        post = frontmatter.load(note)
        post["created"] = post["authored_at"] = base.isoformat()
        note.write_text(frontmatter.dumps(post), encoding="utf-8")
    between = link_engine._StageLock.between_batches
    seen: list[list[str]] = []

    def _probe(stage: link_engine._StageLock) -> None:
        with stage.hold.released():
            seen.append(archive_superseded_pages(vault, apply=False).archived)
        between(stage)

    monkeypatch.setattr(link_engine._StageLock, "between_batches", _probe)
    _link(vault, "threads")

    assert len(_pages(vault, "02-Threads")) == 2
    assert len(seen) == 6
    assert not any(seen)


def test_an_edit_that_lands_mid_run_is_reported(
    vault: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The writer's refusal is reported, never counted as a move."""
    old = _supersede(vault, "eddies")
    monkeypatch.setattr(VaultWriter, "archive_page", lambda *_args: None)

    report = archive_superseded_pages(vault, apply=True)

    assert report.archived == []
    assert report.edited == [old.relative_to(vault).as_posix()]


def test_an_archive_linked_out_of_the_vault_is_refused(
    vault: Path, tmp_path: Path
) -> None:
    """No page is written outside the vault."""
    old = _supersede(vault, "eddies")
    outside = tmp_path / "outside"
    outside.mkdir()
    (vault / ARCHIVE).symlink_to(outside)

    with pytest.raises(ValueError, match="leaves the vault"):
        archive_superseded_pages(vault, apply=True)
    assert old.exists()
    assert list(outside.iterdir()) == []


def test_not_a_vault_is_refused(tmp_path: Path) -> None:
    """A mistyped path is refused before a lock file is made in it."""
    with pytest.raises(ValueError, match="Creek vault"):
        archive_superseded_pages(tmp_path, apply=False)
    assert list(tmp_path.iterdir()) == []


# ---- Nobody reads the archive as live ----


@KINDS
def test_no_reader_takes_an_archived_page_for_a_live_one(
    vault: Path, method: str
) -> None:
    """Not a link target, a link source, a cluster page or a liminal note."""
    old = _supersede(vault, method)
    title = str(frontmatter.load(old)["title"])
    archive_superseded_pages(vault, apply=True)
    moved = _archived(vault, old)
    _write_page(moved.with_name("Points.md"), "[[Note 0]]", title="Points")

    index = build_link_index(vault)
    assert title not in index
    assert old.stem not in index
    assert moved not in iter_link_sources(vault)
    kind = {"eddies": "eddy", "threads": "thread"}[method]
    assert title not in {page.title for page in existing_pages(vault, kind).values()}
    assert (
        _load_liminal_fragments(
            vault / "10-Liminal", privacy_override=PrivacyTierOverride.ALL
        )
        == []
    )
    lonely = _add(vault, 0)
    post = frontmatter.load(lonely)
    post["ingested"] = post["created"] = (now_la() - timedelta(days=99)).isoformat()
    lonely.write_text(frontmatter.dumps(post), encoding="utf-8")
    assert str(lonely) in OrphanScanner(age_days=30).scan(vault).orphan_paths


def test_the_same_cluster_detected_again_gets_a_live_page(vault: Path) -> None:
    """An archived page does not stand in for the page a pass needs."""
    old = _supersede(vault, "eddies")
    archive_superseded_pages(vault, apply=True)
    _pages(vault, "01-Fragments")[-1].unlink()

    _link(vault, "eddies")

    assert old.exists()
    assert _archived(vault, old).exists()


def test_process_never_archives(
    vault: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Archiving is the owner's command: a scheduled run moves nothing."""
    install_canned_provider(monkeypatch, CannedProvider())
    old = _supersede(vault, "eddies")
    source = tmp_path / "source"
    source.mkdir()
    (source / "note.md").write_text("# A note\n\nSome text.", encoding="utf-8")

    Pipeline(config=CreekConfig()).run(source_path=source, vault_path=vault)

    pages = _pages(vault, "03-Eddies")
    assert len(pages) == 4
    assert vault / "03-Eddies" / "Eddy-Map.md" in pages
    assert old.exists()
    assert not (vault / ARCHIVE).exists()
    listed = archive_superseded_pages(vault, apply=False).archived
    assert old.relative_to(vault).as_posix() in listed
    assert "03-Eddies/Eddy-Map.md" not in listed


# ---- Erasure ----


def _archive_a_page_naming(vault: Path, fragment: Path) -> tuple[Path, Path]:
    """Return an archived page and a live one, alike but for where they are.

    Both hold a wiki-link to *fragment* and its id, and the fragment lists
    both pages' ids, which is what the count update reads.
    """
    writer = VaultWriter(vault_path=vault)
    post = frontmatter.load(fragment)
    text = f"[[{post['title']}]] and {post['id']}"
    pages = [
        writer.write_eddy(
            Eddy(id=page_id, title=page_id, description=text, fragment_count=5)
        )
        for page_id in ("eddy-00000001", "eddy-00000002")
    ]
    moved = writer.archive_page(pages[0], "eddy-00000001", "eddy")
    assert moved is not None
    post["eddies"] = ["eddy-00000001", "eddy-00000002"]
    fragment.write_text(frontmatter.dumps(post), encoding="utf-8")
    return moved, pages[1]


def test_erasing_a_fragment_reaches_an_archived_page_as_it_does_a_live_one(
    vault: Path,
) -> None:
    """Links, ids and counts go from both, and the dry run promises the same."""
    fragment = _pages(vault, "01-Fragments")[0]
    title, fragment_id = "Note 0", "frag-old0000000"
    archived, live = _archive_a_page_naming(vault, fragment)

    preview = PurgeEngine(vault, dry_run=True).purge_fragment(fragment_id)
    result = PurgeEngine(vault).purge_fragment(fragment_id)

    assert result.eddies_updated == preview.eddies_updated == 2
    assert result.wikilinks_removed == preview.wikilinks_removed
    for page in (archived, live):
        text = page.read_text(encoding="utf-8")
        assert title not in text
        assert fragment_id not in text
        assert frontmatter.load(page)["fragment_count"] == 4
        assert is_untouched(page.read_bytes())
    live_text = live.read_text(encoding="utf-8").replace("00000002", "00000001")
    assert [
        line for line in live_text.splitlines() if not line.startswith(DIGEST_KEY)
    ] == [
        line
        for line in archived.read_text(encoding="utf-8").splitlines()
        if not line.startswith(DIGEST_KEY)
    ]


def test_erasing_the_vault_takes_the_archive_with_it(vault: Path) -> None:
    """No page, index row or folder name survives."""
    _supersede(vault, "eddies")
    archive_superseded_pages(vault, apply=True)

    PurgeEngine(vault).purge_vault(VAULT_PURGE_CONFIRMATION)

    assert not (vault / ARCHIVE).exists()


# ---- The command ----


def _invoke(vault: Path, *args: str) -> tuple[int, str]:
    """Run ``creek archive-superseded``; return its exit code and output."""
    result = CliRunner().invoke(
        app, ["archive-superseded", "--vault", str(vault), *args]
    )
    return result.exit_code, " ".join(result.output.split())


def test_the_command_previews_unless_told_to_apply(vault: Path) -> None:
    """Dry run by default; ``--apply`` moves the page."""
    old = _supersede(vault, "eddies")
    _write_page(vault / "03-Eddies" / "Legacy.md", id="eddy-0a1b2c3d", title="L")

    code, out = _invoke(vault)
    assert code == 0
    assert "1 page(s) would move to 00-Creek-Meta/Archive/" in out
    assert "--apply" in out
    assert "1 page(s) left: no record" in out
    assert old.exists()

    code, out = _invoke(vault, "--apply")
    assert code == 0
    assert "1 page(s) moved to 00-Creek-Meta/Archive/" in out
    assert not old.exists()


def test_the_command_says_what_it_left_and_why(vault: Path) -> None:
    """An edited page, then an unreadable note, are each named plainly."""
    old = _supersede(vault, "eddies")
    old.write_text(f"{old.read_text()}\nmine\n", encoding="utf-8")
    assert "1 page(s) left: edited since Creek wrote them" in _invoke(vault)[1]

    (vault / "01-Fragments" / "bad.md").write_text("---\na: [\n---\n", encoding="utf-8")
    code, out = _invoke(vault, "--apply")
    assert code == 1
    assert "1 note(s) could not be read" in out


def test_the_command_refuses_what_is_not_a_vault(tmp_path: Path) -> None:
    """Exit 1 with the reason, not a traceback."""
    code, out = _invoke(tmp_path)
    assert code == 1
    assert "does not appear to be a Creek vault" in out
