"""Tests for the rebuildable sidecar fragment index (#2199).

The index is derived data: ``00-Creek-Meta/index.sqlite3`` holds one row per
fragment, kept current by every fragment writer in the same locked section as
the file change, and rebuildable from the markdown at any time. These tests pin
the acceptance criteria of #2199:

* open-or-rebuild, upsert, delete, lookup by id, filtered iteration;
* ``VaultWriter`` creates, rewrites, tombs and restores, and the classify,
  link, manual-review, stand-in-reset and purge rewrites and deletes, update
  the stored rows without a refresh;
* the stored rows equal a fresh rebuild after a random sequence of writes,
  rewrites and deletes;
* an edit made outside Creek is picked up on next use;
* deleting, corrupting or version-bumping the file loses nothing;
* ``creek purge vault`` removes it, and ``/v1/export`` never carries it.
"""

from __future__ import annotations

import logging
import random
import sqlite3
from typing import TYPE_CHECKING, Final

import frontmatter
import pytest
from typer.testing import CliRunner

from creek import embedding_text as embedding_text_module
from creek.classify.classify_engine import _rewrite_frontmatter, _write_fragment
from creek.classify.review_runner import _persist_manual, _read_entry
from creek.cli import app
from creek.config import CreekConfig
from creek.embedding_text import EmbeddingRecipe, embedding_hash, embedding_text
from creek.ingest.pin_ids import _stamp_origin_key
from creek.ingest.refresh import _rewrite_frontmatter as refresh_rewrite
from creek.ingest.refresh import resplit_merged_ai_chat
from creek.link import embeddings as embeddings_module
from creek.link import link_engine
from creek.link.embeddings import (
    content_hash_for_text,
    embeddings_cache_path,
    fragment_embedding_text,
)
from creek.link.link_engine import _load_fragments, _rewrite_member
from creek.models import Fragment, FragmentSource, PrivacyTier, SourcePlatform
from creek.purge.engine import VAULT_PURGE_CONFIRMATION, PurgeEngine
from creek.vault import index as index_module
from creek.vault.index import (
    ANY,
    INDEX_FILENAME,
    SCHEMA_VERSION,
    IndexedFragment,
    LinkKind,
    index_fragment_removed,
    index_fragment_written,
    index_path,
    link_target,
    open_index,
)
from creek.vault.mutations import file_fingerprint
from creek.vault.reader import CORPUS_SUBDIRS, iter_vault_fragments
from creek.vault.stand_in_reset import reset_stand_ins
from creek.vault.writer import VaultWriter
from creek_mcp.vault_export import build_page

if TYPE_CHECKING:
    from pathlib import Path

_SEED: Final[int] = 2199
"""Fixed seed: the random-sequence test is deterministic."""

_STEPS: Final[int] = 40
"""Operations in the random-sequence test."""

_STORED_SQL: Final[str] = (
    "SELECT path, id, mtime_ns, size, privacy_tier, platform, authored_at, "
    "ingested, title, source_id, classification_method, classified_at, "
    "content_hash, body_text_hash, frequencies, eddies, threads, primary_frequency, "
    "declared_tier, skeleton, phase, mode, orientation, dosage, voice_register, "
    "own_voice, written_at, parent_id FROM fragments ORDER BY path"
)


@pytest.fixture
def vault(tmp_path: Path) -> Path:
    """Return a minimal vault that ``VaultWriter`` and ``PurgeEngine`` accept."""
    root = tmp_path / "vault"
    for relative in (
        "00-Creek-Meta/Processing-Log",
        "01-Fragments",
        "10-Liminal/Orphaned",
    ):
        (root / relative).mkdir(parents=True)
    (root / "00-Creek-Meta" / "creek_config.yaml").write_text("{}\n", encoding="utf-8")
    return root


def _fragment(
    number: int,
    *,
    platform: SourcePlatform = SourcePlatform.MARKDOWN,
    tier: PrivacyTier = PrivacyTier.OPEN,
    origin_key: str | None = None,
) -> Fragment:
    """Return a valid fragment with a stable id."""
    return Fragment(
        id=f"frag-idx{number:06d}",
        title=f"Indexed note {number}",
        source=FragmentSource(platform=platform, origin_key=origin_key),
        privacy_tier=tier,
        threads=[f"thread-{number % 3}"],
    )


def _stored(vault_path: Path) -> list[IndexedFragment]:
    """Read the index table raw, with no staleness check."""
    connection = sqlite3.connect(index_path(vault_path))
    try:
        return [IndexedFragment.from_db(r) for r in connection.execute(_STORED_SQL)]
    finally:
        connection.close()


def _rebuilt(tmp_path: Path, vault_path: Path) -> list[IndexedFragment]:
    """Return the rows a from-scratch rebuild of *vault_path* produces."""
    index_path(vault_path).rename(tmp_path / "parked.sqlite3")
    try:
        with open_index(vault_path):
            return _stored(vault_path)
    finally:
        for sibling in index_path(vault_path).parent.glob(f"{INDEX_FILENAME}*"):
            sibling.unlink()
        (tmp_path / "parked.sqlite3").rename(index_path(vault_path))


def _folder_ids(vault_path: Path) -> list[str]:
    """Return every fragment id the markdown holds, by the reader's walk."""
    return sorted(
        fragment.id
        for subdir in CORPUS_SUBDIRS
        for _path, fragment, _body, _raw in iter_vault_fragments(vault_path / subdir)
    )


# ---- open-or-rebuild ------------------------------------------------------


def test_open_builds_the_index_from_existing_markdown(vault: Path) -> None:
    """A vault written before the index existed is indexed on first open."""
    writer = VaultWriter(vault)
    paths = [writer.write_fragment(_fragment(n), body="body") for n in range(3)]

    with open_index(vault) as index:
        row = index.get("frag-idx000001")

    assert index_path(vault).is_file()
    assert [r.id for r in _stored(vault)] == [f"frag-idx{n:06d}" for n in range(3)]
    assert row is not None
    assert row.path == paths[1].relative_to(vault).as_posix()
    assert row.title == "Indexed note 1"
    assert row.privacy_tier == "open"
    assert row.platform == "markdown"
    assert row.threads == ("thread-1",)
    assert row.classification_method is None
    assert row.stamp == (paths[1].stat().st_mtime_ns, paths[1].stat().st_size)


def _hashes_of(path: Path) -> tuple[str, str]:
    """Return the title and title-plus-body hashes of the file at *path*."""
    post = frontmatter.load(path)
    title = str(post["title"])
    return (
        embedding_hash(embedding_text(title, post.content, EmbeddingRecipe.TITLE)),
        embedding_hash(
            embedding_text(title, post.content, EmbeddingRecipe.TITLE_AND_BODY)
        ),
    )


def test_row_hashes_are_the_one_definition_of_both_recipes(vault: Path) -> None:
    """``content_hash`` is the title recipe's hash, ``body_text_hash`` the body's."""
    fragment = _fragment(7)
    path = VaultWriter(vault).write_fragment(
        fragment, body="**ana**: the  river\nwas high today"
    )

    with open_index(vault) as index:
        row = index.get(fragment.id)

    assert row is not None
    assert (row.content_hash, row.body_text_hash) == _hashes_of(path)
    assert row.content_hash == content_hash_for_text(fragment_embedding_text(fragment))
    assert row.body_text_hash != row.content_hash


def test_the_index_and_the_link_stage_share_one_definition() -> None:
    """Both callers bind the very functions of :mod:`creek.embedding_text`.

    There is no mirror to keep equal: the vault index and the embeddings pass
    each import the one text definition and the one hash. Since #2312 each
    builds a fragment's text through the module's own fragment readers.
    """
    assert index_module.fragment_text is embedding_text_module.fragment_text
    assert (
        embeddings_module.fragment_embedding_text
        is embedding_text_module.fragment_embedding_text
    )
    for caller in (index_module, embeddings_module):
        assert caller.embedding_hash is embedding_text_module.embedding_hash
    assert not hasattr(index_module, "hashlib")


def test_the_hashes_go_through_the_one_function(
    vault: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Indexing a row and hashing for the link stage each call ``embedding_hash``."""
    seen: list[str] = []

    def spy(text: str) -> str:
        seen.append(text)
        return embedding_text_module.embedding_hash(text)

    monkeypatch.setattr(index_module, "embedding_hash", spy)
    monkeypatch.setattr(embeddings_module, "embedding_hash", spy)
    fragment = _fragment(8)
    VaultWriter(vault).write_fragment(fragment, body="body words")

    with open_index(vault):
        pass
    indexed = len(seen)
    content_hash_for_text(fragment_embedding_text(fragment))

    assert indexed == len(("title", "title and body"))
    assert seen[-1] == fragment.title
    assert len(seen) == indexed + 1


def test_editing_only_the_body_changes_only_the_body_hash(vault: Path) -> None:
    """A body edit moves ``body_text_hash`` and leaves ``content_hash`` alone."""
    path = VaultWriter(vault).write_fragment(_fragment(9), body="the river was high")
    with open_index(vault) as index:
        before = index.get("frag-idx000009")

    post = frontmatter.load(path)
    post.content = "the bridge was out, and much longer than before"
    path.write_text(frontmatter.dumps(post), encoding="utf-8")

    with open_index(vault) as index:
        after = index.get("frag-idx000009")
    assert before is not None
    assert after is not None
    assert after.content_hash == before.content_hash
    assert after.body_text_hash != before.body_text_hash
    assert (after.content_hash, after.body_text_hash) == _hashes_of(path)


def test_editing_frontmatter_other_than_the_title_changes_neither_hash(
    vault: Path,
) -> None:
    """Tier and thread edits re-read the row but move no embedding hash."""
    path = VaultWriter(vault).write_fragment(_fragment(10), body="the river was high")
    with open_index(vault) as index:
        before = index.get("frag-idx000010")

    post = frontmatter.load(path)
    post["privacy_tier"] = "personal"
    post["threads"] = ["thread-other", "thread-more"]
    path.write_text(frontmatter.dumps(post), encoding="utf-8")

    with open_index(vault) as index:
        after = index.get("frag-idx000010")
    assert before is not None
    assert after is not None
    assert after.privacy_tier == "personal"
    assert after.content_hash == before.content_hash
    assert after.body_text_hash == before.body_text_hash


def test_the_body_never_enters_the_index(vault: Path) -> None:
    """Only the body's hash is stored: no row, skeleton or WAL frame holds it."""
    marker = "riverbody-sentinel-text"
    VaultWriter(vault).write_fragment(_fragment(13), body=f"{marker} more words")

    with open_index(vault) as index:
        row = index.get("frag-idx000013")
        files = _index_file_bytes(vault)

    assert row is not None
    assert marker not in row.skeleton
    assert all(marker.encode() not in data for data in files.values())


def test_a_version_three_index_is_rebuilt_with_body_hashes(vault: Path) -> None:
    """An index from before ``body_text_hash`` is rebuilt on first open."""
    path = VaultWriter(vault).write_fragment(_fragment(14), body="the river was high")
    with open_index(vault):
        pass
    connection = sqlite3.connect(index_path(vault))
    connection.execute("UPDATE fragments SET body_text_hash = 'from-version-3'")
    connection.execute("PRAGMA user_version = 3")
    connection.commit()
    connection.close()

    with open_index(vault) as index:
        row = index.get("frag-idx000014")

    assert SCHEMA_VERSION == 5
    assert row is not None
    assert row.body_text_hash == _hashes_of(path)[1]


def test_deleting_the_index_loses_nothing(tmp_path: Path, vault: Path) -> None:
    """The next open after a delete rebuilds exactly the same rows."""
    writer = VaultWriter(vault)
    for number in range(4):
        writer.write_fragment(_fragment(number), body=f"body {number}")
    with open_index(vault):
        pass
    before = _stored(vault)

    assert _rebuilt(tmp_path, vault) == before
    index_path(vault).unlink()
    with open_index(vault) as index:
        assert index.get("frag-idx000003") is not None
    assert _stored(vault) == before


def test_a_corrupt_index_is_rebuilt_not_raised(vault: Path) -> None:
    """Garbage bytes in the file are discarded and rebuilt silently."""
    VaultWriter(vault).write_fragment(_fragment(1), body="body")
    index_path(vault).write_bytes(b"this is not a database" * 100)

    with open_index(vault) as index:
        assert index.get("frag-idx000001") is not None


def test_a_schema_version_mismatch_triggers_a_rebuild(vault: Path) -> None:
    """A file from another schema version is rebuilt, never an error."""
    VaultWriter(vault).write_fragment(_fragment(1), body="body")
    connection = sqlite3.connect(index_path(vault))
    connection.execute("CREATE TABLE fragments (path TEXT)")
    connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
    connection.commit()
    connection.close()

    with open_index(vault) as index:
        assert index.get("frag-idx000001") is not None


def test_an_interrupted_rebuild_is_finished_on_next_open(vault: Path) -> None:
    """A rebuild that never marked itself complete is resumed."""
    VaultWriter(vault).write_fragment(_fragment(1), body="body")
    with open_index(vault):
        pass
    connection = sqlite3.connect(index_path(vault))
    connection.execute("DELETE FROM fragments")
    connection.execute("DELETE FROM index_state")
    connection.commit()
    connection.close()

    with open_index(vault):
        pass

    assert [row.id for row in _stored(vault)] == ["frag-idx000001"]


# ---- writer upkeep --------------------------------------------------------


def test_vault_writer_create_rewrite_tomb_restore_keep_rows_current(
    vault: Path,
) -> None:
    """Each VaultWriter lifecycle step leaves the stored row matching the file."""
    with open_index(vault):
        pass
    writer = VaultWriter(vault)
    fragment = _fragment(1)

    created = writer.write_fragment(fragment, body="first")
    assert [(r.id, r.stamp) for r in _stored(vault)] == [
        (fragment.id, (created.stat().st_mtime_ns, created.stat().st_size))
    ]

    rewritten = writer.update_fragment(fragment, "a much longer second body")
    assert rewritten is not None
    assert _stored(vault)[0].size == rewritten.stat().st_size

    assert writer.tomb_fragment(fragment.id) is not None
    assert _stored(vault) == []

    restored = writer.restore_fragment(fragment)
    assert restored is not None
    assert [r.path for r in _stored(vault)] == [restored.relative_to(vault).as_posix()]


def test_upkeep_without_an_index_creates_nothing(vault: Path) -> None:
    """A vault with no index is indexed by its next open, not by a writer."""
    VaultWriter(vault).write_fragment(_fragment(1), body="body")

    assert not index_path(vault).exists()


def test_upkeep_outside_the_corpus_is_a_no_op(vault: Path) -> None:
    """A path outside every corpus subtree is never indexed."""
    with open_index(vault):
        pass
    outside = vault / "10-Liminal" / "note.md"
    outside.write_text("---\ntype: fragment\n---\n", encoding="utf-8")

    index_fragment_written(outside)

    assert _stored(vault) == []


def test_upkeep_on_a_broken_index_never_raises_and_marks_it_stale(
    vault: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A failed upkeep logs no content and makes the next open refresh."""
    with open_index(vault):
        pass
    index_path(vault).write_bytes(b"garbage" * 1000)
    caplog.set_level(logging.WARNING)

    path = VaultWriter(vault).write_fragment(_fragment(9), body="secret body")
    index_fragment_removed(path)

    assert (index_path(vault).parent / f"{INDEX_FILENAME}-stale").exists()
    assert "Indexed note 9" not in caplog.text
    assert "frag-idx000009" not in caplog.text
    assert path.name not in caplog.text
    with open_index(vault) as index:
        assert index.get("frag-idx000009") is not None
    assert not (index_path(vault).parent / f"{INDEX_FILENAME}-stale").exists()


def test_classify_rewrites_update_the_row(vault: Path) -> None:
    """A classification write and a frontmatter-only rewrite reach the index."""
    with open_index(vault):
        pass
    fragment = _fragment(2)
    path = VaultWriter(vault).write_fragment(fragment, body="body")
    raw = frontmatter.load(path).metadata

    _write_fragment(
        md_file=path,
        fragment=fragment,
        body="body",
        method="llm",
        raw=raw,
        reasoning="",
    )
    assert _stored(vault)[0].classification_method == "llm"

    _rewrite_frontmatter(
        md_file=path, body="body", metadata={**raw, "title": "Renamed by classify"}
    )
    (row,) = _stored(vault)
    assert row.title == "Renamed by classify"
    assert row.stamp == (path.stat().st_mtime_ns, path.stat().st_size)


def test_link_member_rewrite_updates_the_row(vault: Path) -> None:
    """A link pass stamping a member's eddies reaches the index."""
    with open_index(vault):
        pass
    fragment = _fragment(3)
    path = VaultWriter(vault).write_fragment(fragment, body="body")
    linked = fragment.model_copy(update={"eddies": ["eddy-a"]})

    assert _rewrite_member(linked, (path, file_fingerprint(path)), "eddies") == 1

    assert _stored(vault)[0].eddies == ("eddy-a",)


def test_manual_review_save_updates_the_row(vault: Path) -> None:
    """A manual-review decision reaches the index."""
    with open_index(vault):
        pass
    path = VaultWriter(vault).write_fragment(_fragment(4), body="body")
    entry = _read_entry(path)
    assert entry is not None

    _persist_manual(vault, entry, entry.fragment)

    assert _stored(vault)[0].classification_method == "manual"


def test_stand_in_reset_updates_the_row(vault: Path) -> None:
    """The owner-triggered reset of ``rules`` stamps reaches the index."""
    path = VaultWriter(vault).write_fragment(_fragment(5), body="body")
    post = frontmatter.load(path)
    post["classification_method"] = "rules"
    path.write_text(frontmatter.dumps(post), encoding="utf-8")
    with open_index(vault):
        pass
    assert _stored(vault)[0].classification_method == "rules"

    reset_stand_ins(vault, dry_run=False)

    assert _stored(vault)[0].classification_method == "none"


def test_purge_fragment_and_classifications_update_the_index(vault: Path) -> None:
    """Scoped purges delete and rewrite rows, and leave no title behind."""
    writer = VaultWriter(vault)
    writer.write_fragment(_fragment(6), body="body")
    writer.write_fragment(_fragment(8), body="body")
    with open_index(vault):
        pass

    PurgeEngine(vault).purge_fragment("frag-idx000006")
    assert [r.id for r in _stored(vault)] == ["frag-idx000008"]
    on_disk = b"".join(
        sibling.read_bytes()
        for sibling in index_path(vault).parent.glob(f"{INDEX_FILENAME}*")
    )
    assert b"Indexed note 6" not in on_disk

    PurgeEngine(vault).purge_classifications()
    (row,) = _stored(vault)
    path = vault / row.path
    assert row.stamp == (path.stat().st_mtime_ns, path.stat().st_size)


def test_purge_vault_removes_the_index(vault: Path) -> None:
    """``creek purge vault`` destroys the index and its SQLite siblings."""
    VaultWriter(vault).write_fragment(_fragment(1), body="body")
    index = open_index(vault)
    try:
        PurgeEngine(vault).purge_vault(VAULT_PURGE_CONFIRMATION)
    finally:
        index.close()

    leftovers = list(index_path(vault).parent.glob(f"{INDEX_FILENAME}*"))
    assert not index_path(vault).exists()
    assert leftovers == []


# ---- reads ----------------------------------------------------------------


def test_iter_filters_by_tier_platform_method_watermark_and_subtree(
    vault: Path,
) -> None:
    """Each filter narrows the rows exactly as the SQL and Python agree."""
    writer = VaultWriter(vault)
    first = writer.write_fragment(_fragment(1), body="b")
    writer.write_fragment(
        _fragment(2, platform=SourcePlatform.JOURNAL, tier=PrivacyTier.INTIMATE),
        body="b",
    )
    third = writer.write_fragment(_fragment(3, tier=PrivacyTier.PERSONAL), body="b")
    raw = frontmatter.load(third).metadata
    _write_fragment(
        md_file=third,
        fragment=_fragment(3, tier=PrivacyTier.PERSONAL),
        body="b",
        method="llm",
        raw=raw,
        reasoning="",
    )

    with open_index(vault) as index:
        by_tier = [r.id for r in index.iter(privacy_tier="intimate")]
        by_platform = [r.id for r in index.iter(platform="markdown")]
        unclassified = [r.id for r in index.iter(classification_method=None)]
        llm = [r.id for r in index.iter(classification_method="llm")]
        everything = [r.id for r in index.iter(classification_method=ANY)]
        newer = [r.id for r in index.iter(modified_after_ns=first.stat().st_mtime_ns)]
        elsewhere = list(index.iter(subtree="09-Reference"))
        corpus = [r.id for r in index.iter(subtree="01-Fragments")]

    assert by_tier == ["frag-idx000002"]
    assert sorted(by_platform) == ["frag-idx000001", "frag-idx000003"]
    assert sorted(unclassified) == ["frag-idx000001", "frag-idx000002"]
    assert llm == ["frag-idx000003"]
    assert sorted(everything) == sorted(corpus)
    assert len(everything) == 3
    assert "frag-idx000001" not in newer
    assert "frag-idx000003" in newer
    assert elsewhere == []


def test_iter_pages_through_more_rows_than_one_page(
    vault: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Keyset paging returns every row exactly once, across page boundaries."""
    monkeypatch.setattr(index_module, "ITER_PAGE_SIZE", 3)
    writer = VaultWriter(vault)
    count = 10
    for number in range(count):
        writer.write_fragment(_fragment(number), body="b")

    with open_index(vault) as index:
        ids = [row.id for row in index.iter()]

    assert ids == sorted(set(ids), key=ids.index)
    assert sorted(ids) == [f"frag-idx{n:06d}" for n in range(count)]


def test_an_outside_edit_is_picked_up_on_next_use(vault: Path) -> None:
    """Obsidian-style edits, creates and deletes are seen without a Creek write."""
    writer = VaultWriter(vault)
    path = writer.write_fragment(_fragment(1), body="b")
    doomed = writer.write_fragment(_fragment(2), body="b")
    with open_index(vault):
        pass

    post = frontmatter.load(path)
    post["title"] = "Edited in Obsidian, a longer title"
    post["privacy_tier"] = "personal"
    path.write_text(frontmatter.dumps(post), encoding="utf-8")
    doomed.unlink()
    born = vault / "01-Fragments" / "outside.md"
    born.write_text(
        frontmatter.dumps(
            frontmatter.Post("b", **_fragment(3).model_dump(mode="json"))
        ),
        encoding="utf-8",
    )

    with open_index(vault) as index:
        edited = index.get("frag-idx000001")
        assert edited is not None
        assert edited.title == "Edited in Obsidian, a longer title"
        assert index.get("frag-idx000002") is None
        assert [r.id for r in index.iter(privacy_tier="open")] == []
        assert index.refresh() == 1
        assert [r.id for r in index.iter(privacy_tier="personal")] == ["frag-idx000001"]
        assert index.get("frag-idx000003") is not None


def test_upsert_and_delete(vault: Path) -> None:
    """The explicit upkeep calls store and forget rows."""
    path = VaultWriter(vault).write_fragment(_fragment(1), body="b")
    with open_index(vault) as index:
        assert index.upsert(path) is not None
        assert index.upsert(vault / "10-Liminal" / "x.md") is None
        assert index.delete("frag-idx000001") == 1
        assert _stored(vault) == []
        assert index.delete("frag-idx000001") == 0
        assert index.get("frag-idx000001") is None
        assert index.upsert(path) is not None
        assert index.get("frag-idx000001") is not None


def test_a_file_that_stops_being_a_fragment_drops_its_row(vault: Path) -> None:
    """A row whose file no longer validates is removed, not served."""
    path = VaultWriter(vault).write_fragment(_fragment(1), body="b")
    with open_index(vault) as index:
        path.write_text("---\ntype: note\n---\nplain\n", encoding="utf-8")
        assert index.get("frag-idx000001") is None
        assert list(index.iter()) == []
    assert _stored(vault) == []


def test_export_never_carries_the_index(vault: Path) -> None:
    """``/v1/export`` pages hold fragments only; the index is not one."""
    VaultWriter(vault).write_fragment(_fragment(1), body="b")
    with open_index(vault):
        pass

    page = build_page(vault, None, limit=50, content_bytes=1_000_000)

    assert INDEX_FILENAME not in page.model_dump_json()
    assert [item.fragment_id for item in page.fragments] == ["frag-idx000001"]


# ---- index equals folder --------------------------------------------------


def _random_step(
    rng: random.Random,
    writer: VaultWriter,
    vault_path: Path,
    live: dict[str, Fragment],
    tombed: dict[str, Fragment],
    counter: list[int],
) -> None:
    """Apply one random write, rewrite, tomb, restore or delete."""
    choice = rng.choice(
        ("write", "write", "rewrite", "tomb", "restore", "purge", "edit")
    )
    if choice == "write" or not live:
        counter[0] += 1
        platform = rng.choice((SourcePlatform.MARKDOWN, SourcePlatform.JOURNAL))
        fragment = _fragment(counter[0], platform=platform)
        writer.write_fragment(fragment, body="b" * rng.randint(1, 50))
        live[fragment.id] = fragment
        return
    fragment_id = rng.choice(sorted(live))
    fragment = live[fragment_id]
    if choice == "rewrite":
        writer.update_fragment(
            fragment, "c" * rng.randint(1, 80), reclassify_threshold=0.5
        )
    elif choice == "tomb":
        writer.tomb_fragment(fragment_id)
        tombed[fragment_id] = live.pop(fragment_id)
    elif choice == "restore" and tombed:
        back = rng.choice(sorted(tombed))
        writer.restore_fragment(tombed[back])
        live[back] = tombed.pop(back)
    elif choice == "purge":
        PurgeEngine(vault_path).purge_fragment(fragment_id)
        live.pop(fragment_id)
    else:
        path = writer.find_fragment(fragment_id)
        assert path is not None
        _rewrite_frontmatter(
            md_file=path,
            body="d",
            metadata={**frontmatter.load(path).metadata, "title": f"T{rng.random()}"},
        )


def test_index_equals_folder_after_a_random_sequence(
    tmp_path: Path, vault: Path
) -> None:
    """Upkeep alone keeps the stored rows equal to a rebuild from markdown."""
    with open_index(vault):
        pass
    rng = random.Random(_SEED)
    writer = VaultWriter(vault)
    live: dict[str, Fragment] = {}
    tombed: dict[str, Fragment] = {}
    counter = [0]

    for _ in range(_STEPS):
        _random_step(rng, writer, vault, live, tombed, counter)
        stored = _stored(vault)
        assert sorted(row.id for row in stored) == _folder_ids(vault)
        assert sorted(stored, key=lambda r: r.path) == _rebuilt(tmp_path, vault)

    assert sorted(live) == _folder_ids(vault)


def test_every_statement_names_the_same_columns() -> None:
    """The upsert and both selects agree on the columns and their order."""

    def columns(statement: str) -> list[str]:
        body = statement.split("SELECT", 1)[-1].split("FROM", 1)[0]
        if "INSERT" in statement:
            body = statement.split("(", 1)[1].split(")", 1)[0]
        return [name.strip() for name in body.split(",")]

    expected = columns(index_module._UPSERT)
    assert expected[:2] == ["path", "id"]
    assert len(expected) == len(IndexedFragment.__slots__)
    assert columns(index_module._SELECT_PAGE) == expected
    assert columns(index_module._SELECT_BY_ID) == expected
    assert columns(index_module._SELECT_OWN_CELL) == expected


def test_a_refresh_of_an_unchanged_vault_opens_no_file(
    vault: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fragments and plain notes alike are judged by stamp, not re-parsed."""
    VaultWriter(vault).write_fragment(_fragment(1), body="b")
    (vault / "01-Fragments" / "plain-note.md").write_text("just a note\n")
    with open_index(vault):
        pass
    opened: list[Path] = []
    real_load = index_module._load_fragment

    def counting_load(path: Path) -> object:
        opened.append(path)
        return real_load(path)

    monkeypatch.setattr(index_module, "_load_fragment", counting_load)

    with open_index(vault) as index:
        assert index.refresh() == 0

    assert opened == []


@pytest.mark.parametrize("recipe", list(EmbeddingRecipe))
def test_an_all_fresh_link_pass_opens_no_file_and_embeds_nothing(
    vault: Path, monkeypatch: pytest.MonkeyPatch, recipe: EmbeddingRecipe
) -> None:
    """Under either recipe, a vault whose rows are all fresh is left unread (#2311)."""
    for number in range(3):
        VaultWriter(vault).write_fragment(_fragment(number), body=f"body {number}")

    def pass_once() -> link_engine.EmbeddingPass:
        fragments, _seen, sources = _load_fragments(vault)
        return link_engine._load_or_compute_embeddings(
            fragments=fragments,
            config=CreekConfig(),
            cache_path=embeddings_cache_path(vault),
            inputs=link_engine.EmbeddingInputs(
                recipe=recipe, vault_path=vault, sources=sources
            ),
        )

    pass_once()
    opened: list[Path] = []
    real_load = index_module._load_fragment

    def counting_load(path: Path) -> object:
        opened.append(path)
        return real_load(path)

    monkeypatch.setattr(index_module, "_load_fragment", counting_load)

    warm = pass_once()

    assert opened == []
    assert warm.computed == 0
    assert warm.reused == 3


# ---- writers that can carry user text (redaction, migrations) -------------


_OLD_TEXT: Final[bytes] = b"alice@example.com"
"""A title fragment the redactor's ``email`` pattern replaces."""


def _index_file_bytes(vault_path: Path) -> dict[str, bytes]:
    """Return every ``index.sqlite3*`` file under ``00-Creek-Meta/`` by name."""
    return {
        sibling.name: sibling.read_bytes()
        for sibling in index_path(vault_path).parent.glob(f"{INDEX_FILENAME}*")
    }


def test_redaction_leaves_no_old_title_in_the_index(vault: Path) -> None:
    """``creek redact --apply`` scrubs the old title and hashes from the db and WAL."""
    fragment = _fragment(11).model_copy(
        update={"title": "Mail alice@example.com about the plan"}
    )
    path = VaultWriter(vault).write_fragment(
        fragment, body="see the title, or write to alice@example.com"
    )
    with open_index(vault) as index:
        original = index.get(fragment.id)
    assert original is not None
    old_hashes = (
        original.content_hash.encode(),
        original.body_text_hash.encode(),
    )
    assert any(_OLD_TEXT in data for data in _index_file_bytes(vault).values())
    assert any(old_hashes[1] in data for data in _index_file_bytes(vault).values())

    result = CliRunner().invoke(
        app,
        [
            "redact",
            "--apply",
            "--source",
            str(vault / "01-Fragments"),
            "--vault",
            str(vault),
        ],
        input="y\n",
    )

    assert result.exit_code == 0, result.output
    assert _OLD_TEXT not in path.read_bytes()
    files = _index_file_bytes(vault)
    assert INDEX_FILENAME in files
    leaking = sorted(
        name
        for name, data in files.items()
        if _OLD_TEXT in data or any(digest in data for digest in old_hashes)
    )
    assert leaking == []
    (row,) = _stored(vault)
    assert row.stamp == (path.stat().st_mtime_ns, path.stat().st_size)
    with open_index(vault) as index:
        redacted = index.get(fragment.id)
    assert redacted is not None
    assert "[REDACTED" in redacted.title
    assert "alice@example.com" not in redacted.title


def test_pin_ids_stamp_updates_the_row(vault: Path) -> None:
    """The ``--pin-source-ids`` origin-key stamp reaches the index."""
    path = VaultWriter(vault).write_fragment(_fragment(12), body="b")
    with open_index(vault):
        pass

    _stamp_origin_key(path, "notes/private-name.md")

    (row,) = _stored(vault)
    assert row.source_id == "notes/private-name.md"
    assert row.stamp == (path.stat().st_mtime_ns, path.stat().st_size)


def test_refresh_dates_rewrite_updates_the_row(vault: Path) -> None:
    """The ``--refresh-dates`` frontmatter rewrite reaches the index."""
    path = VaultWriter(vault).write_fragment(_fragment(13), body="b")
    with open_index(vault):
        pass
    metadata = frontmatter.load(path).metadata
    metadata["authored_at"] = "2020-02-03T04:05:06-08:00"

    refresh_rewrite(path, metadata)

    (row,) = _stored(vault)
    assert row.authored_at == "2020-02-03T04:05:06-08:00"
    assert row.stamp == (path.stat().st_mtime_ns, path.stat().st_size)


def test_ai_chat_resplit_replaces_the_merged_row(vault: Path) -> None:
    """``--refresh-ai-chat`` (the ``turns`` split) drops the merged file's row.

    :mod:`creek.ingest.turns` only classifies a body; the resplit in
    :mod:`creek.ingest.refresh` writes the two halves through ``VaultWriter``
    and unlinks the merged file, which is the write this pins.
    """
    merged = _fragment(14, platform=SourcePlatform.CHATGPT)
    body = (
        "# Chat\n\n"
        "> **User**: my private question\n"
        ">\n"
        "> **Assistant**: the model's reply\n"
    )
    path = VaultWriter(vault).write_fragment(merged, body=body)
    with open_index(vault):
        pass
    merged_relpath = path.relative_to(vault).as_posix()

    result = resplit_merged_ai_chat(vault)

    assert result.resplit == 1
    assert not path.exists()
    stored = _stored(vault)
    assert merged_relpath not in {row.path for row in stored}
    assert merged.id not in {row.id for row in stored}
    assert sorted(row.id for row in stored) == _folder_ids(vault)
    assert len(stored) == 2


def test_find_with_source_at_and_non_fragment_paths(vault: Path) -> None:
    """The #2200 lookups: every copy of an id, a source's rows, a path, the notes."""
    writer = VaultWriter(vault)
    first = writer.write_fragment(_fragment(1, origin_key="src-a"), body="b")
    writer.write_fragment(_fragment(2, origin_key="src-b"), body="b")
    note = vault / "01-Fragments" / "Loose" / "note.md"
    note.parent.mkdir(parents=True)
    note.write_text("---\ntype: note\n---\nplain\n", encoding="utf-8")

    with open_index(vault) as index:
        assert [row.path for row in index.find("frag-idx000001")] == [
            first.relative_to(vault).as_posix()
        ]
        assert [row.id for row in index.with_source("src-b")] == ["frag-idx000002"]
        assert index.non_fragment_paths("01-Fragments") == [
            "01-Fragments/Loose/note.md"
        ]
        assert index.at(first.relative_to(vault).as_posix()) is not None
        assert index.at("01-Fragments/Loose/note.md") is None
        assert index.at("10-Liminal/Orphaned/x.md") is None


def test_at_reads_a_file_the_index_has_never_seen(vault: Path) -> None:
    """A path written outside Creek after the last refresh is read, not missed."""
    writer = VaultWriter(vault)
    with open_index(vault) as index:
        path = writer.write_fragment(_fragment(3), body="b")
        index.delete("frag-idx000003")

        row = index.at(path.relative_to(vault).as_posix())

    assert row is not None
    assert row.id == "frag-idx000003"
    assert row.declared_tier == "open"
    assert row.primary_frequency == "unclassified"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("[[River]]", "River"),
        ("[[River|the river]]", "River"),
        (" River ", "River"),
        ("[[ ]]", None),
        (None, None),
        (7, None),
    ],
)
def test_a_link_names_one_page_however_it_is_spelled(
    raw: object, expected: str | None
) -> None:
    """One reading of ``threads:`` and ``eddies:`` entries, shared by every caller."""
    assert link_target(raw) == expected


def test_members_are_every_fresh_row_linking_to_a_page(vault: Path) -> None:
    """Any author and any tier, minus a file that stopped linking or left."""
    writer = VaultWriter(vault)
    paths = [
        writer.write_fragment(
            _fragment(number, tier=tier).model_copy(
                update={"eddies": ["[[River|water]]"], "threads": ["River"]}
            ),
            body=f"body {number}",
        )
        for number, tier in enumerate(
            (PrivacyTier.OPEN, PrivacyTier.INTIMATE, PrivacyTier.OPEN, PrivacyTier.OPEN)
        )
    ]
    writer.write_fragment(_fragment(9), body="unlinked")
    with open_index(vault) as index:
        before = [row.id for row in index.members(LinkKind.EDDY, "River")]
        post = frontmatter.load(paths[2])
        post["eddies"] = []
        paths[2].write_text(frontmatter.dumps(post), encoding="utf-8")
        paths[3].unlink()
        eddy = [row.id for row in index.members(LinkKind.EDDY, "River")]
        thread = [row.id for row in index.members(LinkKind.THREAD, "River")]

    assert before == [f"frag-idx{number:06d}" for number in range(4)]
    assert eddy == ["frag-idx000000", "frag-idx000001"]
    assert thread == ["frag-idx000000", "frag-idx000001", "frag-idx000002"]


def test_deleting_by_id_forgets_the_links_too(vault: Path) -> None:
    """A purged fragment leaves no link record naming its threads."""
    VaultWriter(vault).write_fragment(_fragment(1), body="body")
    with open_index(vault) as index:
        index.delete("frag-idx000001")
        left = index._connection.execute("SELECT * FROM fragment_links").fetchall()

    assert left == []
