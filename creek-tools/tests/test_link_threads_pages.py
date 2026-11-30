"""Bulk thread-page materialisation via ``creek link --method threads`` (#718).

The threads linker detects narrative threads over the existing
:class:`~creek.link.threads.ThreadDetector` and writes one page per thread via
:meth:`~creek.vault.writer.VaultWriter.write_thread`, so 02-Threads is populated
in bulk instead of one ``creek compile`` per thread. These tests pin the
end-to-end command path, the fragment-link↔page relationship, and idempotency.

Embeddings are patched to one fixed vector per fragment, so every pair clears
the similarity gate deterministically (the shared conftest mock returns
*random* vectors). Threads join on similarity only since #2159, so a pass with
no vectors is refused, which the last test here pins. The detector's
similarity semantics are covered in ``test_link.py``; here the unit under test
is page materialisation.
"""

from __future__ import annotations

from datetime import timedelta
from typing import TYPE_CHECKING

import frontmatter
import pytest
from typer.testing import CliRunner

from creek.cli import app
from creek.config import CreekConfig
from creek.link import link_engine
from creek.link.link_engine import run_link
from creek.models import (
    Fragment,
    FragmentSource,
    Frequency,
    FrequencyClassification,
    SourcePlatform,
    Thread,
)
from creek.time import now_la
from tests.helpers import write_fragment_file

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

runner = CliRunner()


def _one_topic(
    *, fragments: list[Fragment], **_kwargs: object
) -> link_engine.EmbeddingPass:
    """Answer every fragment with the same vector: one topic, deterministic."""
    return link_engine.EmbeddingPass(
        vectors={fragment.id: [1.0, 0.0, 0.0] for fragment in fragments},
        computed=0,
        reused=0,
        # #1337: no vectors were computed, so none were persisted either.
        persisted=0,
    )


@pytest.fixture(autouse=True)
def _one_topic_vectors(
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[None]:
    """Give every fragment one fixed vector, so the cosine gate is deterministic."""
    monkeypatch.setattr(link_engine, "_load_or_compute_embeddings", _one_topic)
    yield


def _thread_corpus(vault: Path) -> None:
    """Write three F5 fragments dated within the window so they form a thread."""
    # VaultWriter requires the meta + fragments scaffold to exist before it will
    # materialise pages; write_fragment_file creates 01-Fragments, so add the
    # other required dir. 02-Threads/{status}/ is created by the writer.
    (vault / "00-Creek-Meta").mkdir(parents=True, exist_ok=True)
    base = now_la() - timedelta(days=1)
    for i in range(3):
        write_fragment_file(
            vault=vault,
            fragment=Fragment(
                id=f"frag-thread0000{i:03d}",
                title=f"Thread member {i}",
                source=FragmentSource(platform=SourcePlatform.MARKDOWN),
                authored_at=base - timedelta(days=i),
                frequency=FrequencyClassification(primary=Frequency.F5),
            ),
            body=f"Shared achievism theme, entry {i}.",
        )


def _thread_pages(vault: Path) -> list[Path]:
    """Return the thread markdown pages written under 02-Threads/."""
    return [
        p for p in (vault / "02-Threads").rglob("*.md") if not p.name.startswith(".")
    ]


def test_link_threads_writes_one_page_per_detected_thread(tmp_path: Path) -> None:
    """``run_link(method="threads")`` materialises a page for each thread."""
    vault = tmp_path / "vault"
    _thread_corpus(vault)

    summary = run_link(
        vault_path=vault,
        config=CreekConfig(),
        method="threads",
        rebuild=False,
    )

    assert summary.method == "threads"
    assert summary.fragment_count == 3
    assert summary.threads_detected == 1
    assert summary.threads_written == summary.threads_detected
    assert summary.skipped_materialisation == 0
    pages = _thread_pages(vault)
    assert len(pages) == summary.threads_written
    # Pages route under a status subfolder (Active/Dormant/Resolved).
    assert all(p.parent.parent.name == "02-Threads" for p in pages)
    assert all(p.parent.name in {"Active", "Dormant", "Resolved"} for p in pages)


def test_fragment_thread_links_target_written_pages(tmp_path: Path) -> None:
    """Each fragment ``threads:`` wiki-link names a thread that now has a page.

    Resolution is asserted against each page's frontmatter ``title`` (which is
    exactly the wiki-link target), not the on-disk filename: pages are written
    with a ``{date}-{title}`` stem by the shared VaultWriter — the same
    behaviour the eddies path already has — so the bare ``[[title]]`` link does
    not byte-match the filename. Truly date-prefix-resolving Obsidian links is a
    documented follow-up, out of scope for "reuse the existing writer".
    """
    vault = tmp_path / "vault"
    _thread_corpus(vault)

    summary = run_link(
        vault_path=vault,
        config=CreekConfig(),
        method="threads",
        rebuild=False,
    )
    assert summary.member_fragments_updated >= 1

    page_titles = {
        str(frontmatter.load(p).metadata.get("title", "")) for p in _thread_pages(vault)
    }
    # Every page also aliases its bare title, so a fragment's ``[[<title>]]``
    # link resolves to the ``{date}-<title>.md`` filename in stock Obsidian.
    page_aliases: set[str] = set()
    for page in _thread_pages(vault):
        page_aliases.update(
            str(a) for a in frontmatter.load(page).metadata.get("aliases", [])
        )

    linked_titles: set[str] = set()
    for frag_file in (vault / "01-Fragments").rglob("*.md"):
        post = frontmatter.load(frag_file)
        for link in post.metadata.get("threads", []):
            linked_titles.add(str(link).strip("[]"))

    assert linked_titles, "expected fragments to carry threads: wiki-links"
    assert linked_titles <= page_titles, (
        f"thread links {linked_titles - page_titles} have no page with that title"
    )
    assert linked_titles <= page_aliases, (
        f"thread links {linked_titles - page_aliases} do not resolve to a page alias"
    )


def test_link_threads_is_idempotent(tmp_path: Path) -> None:
    """Re-running the threads linker overwrites pages with identical bytes."""
    vault = tmp_path / "vault"
    _thread_corpus(vault)

    run_link(vault_path=vault, config=CreekConfig(), method="threads", rebuild=False)
    pages = sorted(_thread_pages(vault))
    snapshot = {p: p.read_bytes() for p in pages}
    assert snapshot, "expected thread pages to be written"

    second = run_link(
        vault_path=vault, config=CreekConfig(), method="threads", rebuild=False
    )
    after = sorted(_thread_pages(vault))
    assert after == pages, "re-run must not create or drop pages"
    assert second.threads_written == len(pages)
    for path, original in snapshot.items():
        assert path.read_bytes() == original, f"{path} changed on re-run"


def test_link_threads_no_detection_is_a_clean_noop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When no thread forms, the linker writes nothing and reports zeros.

    Three fragments with mutually orthogonal vectors never clear the cosine
    gate — exercising the ``if not threads`` early-return branch in
    ``_run_threads``.
    """

    def orthogonal(
        *, fragments: list[Fragment], **_kwargs: object
    ) -> link_engine.EmbeddingPass:
        vectors = {
            fragment.id: [1.0 if axis == index else 0.0 for axis in range(3)]
            for index, fragment in enumerate(fragments)
        }
        return link_engine.EmbeddingPass(
            vectors=vectors, computed=0, reused=0, persisted=0
        )

    monkeypatch.setattr(link_engine, "_load_or_compute_embeddings", orthogonal)
    vault = tmp_path / "vault"
    (vault / "00-Creek-Meta").mkdir(parents=True, exist_ok=True)
    for i in range(3):
        write_fragment_file(
            vault=vault,
            fragment=Fragment(
                id=f"frag-loner00000{i:03d}",
                title=f"Loner {i}",
                source=FragmentSource(platform=SourcePlatform.MARKDOWN),
                authored_at=now_la() - timedelta(days=i),
            ),
            body=f"Unrelated note {i}.",
        )

    summary = run_link(
        vault_path=vault, config=CreekConfig(), method="threads", rebuild=False
    )

    assert summary.method == "threads"
    assert summary.fragment_count == 3
    assert summary.threads_detected == 0
    assert summary.threads_written == 0
    assert summary.member_fragments_updated == 0
    assert summary.link_count == 0
    assert _thread_pages(vault) == []


def test_link_threads_cli_reports_pages(tmp_path: Path) -> None:
    """``creek link --method threads`` exits 0 and reports written pages."""
    vault = tmp_path / "vault"
    _thread_corpus(vault)

    result = runner.invoke(app, ["link", "--method", "threads", "--vault", str(vault)])

    assert result.exit_code == 0, result.output
    assert "Threads linker" in result.output
    assert "02-Threads" in result.output
    assert "page(s) written" in result.output


def _two_thread_corpus(vault: Path) -> None:
    """Seed two separable thread groups so exactly one page write can fail.

    Companion to :func:`_thread_corpus`, which seeds one thread. The
    groups are kept apart twice over — different primary frequencies
    (no topic overlap) and ~200 days apart (outside the 30-day pairing
    window) — so detection reliably yields two threads.

    Args:
        vault: Vault root.
    """
    (vault / "00-Creek-Meta").mkdir(parents=True, exist_ok=True)
    groups = (
        ("recent", Frequency.F5, 1, "Ceramics studio glazing"),
        ("older", Frequency.F1, 200, "Bicycle drivetrain overhaul"),
    )
    for prefix, frequency, base_days, title in groups:
        base = now_la() - timedelta(days=base_days)
        for i in range(3):
            write_fragment_file(
                vault=vault,
                fragment=Fragment(
                    id=f"frag-1382-{prefix}-{i:03d}",
                    title=title,
                    source=FragmentSource(platform=SourcePlatform.MARKDOWN),
                    authored_at=base - timedelta(days=i),
                    frequency=FrequencyClassification(primary=frequency),
                ),
                body=f"{title}, entry {i}.",
            )


def _fragment_files(vault: Path) -> list[Path]:
    """Return every fragment markdown file under ``01-Fragments``.

    Args:
        vault: Vault root.

    Returns:
        The fragment files, path-sorted.
    """
    return sorted(
        p for p in (vault / "01-Fragments").rglob("*.md") if not p.name.startswith(".")
    )


def test_link_threads_failed_page_write_leaves_members_unstamped(
    tmp_path: Path,
) -> None:
    """A failed thread-page write must not stamp its wikilink onto members (#1382).

    Two threads are detected and exactly one page write fails. The
    surviving thread's members must carry its link; the failed thread's
    members must stay byte-identical on disk. Asserted against real vault
    state — a count-only assertion is satisfied by a vault full of
    dangling links.
    """
    from unittest.mock import patch

    from creek.vault.writer import VaultWriter

    vault = tmp_path / "vault"
    _two_thread_corpus(vault)
    before = {path: path.read_bytes() for path in _fragment_files(vault)}

    real_write_thread = VaultWriter.write_thread
    failed_titles: list[str] = []

    def _fail_first(writer: VaultWriter, thread: Thread) -> Path:
        if not failed_titles:
            failed_titles.append(thread.title)
            raise OSError("disk full")
        return real_write_thread(writer, thread)

    with patch(
        "creek.link.link_engine.VaultWriter.write_thread",
        autospec=True,
        side_effect=_fail_first,
    ):
        summary = run_link(
            vault_path=vault,
            config=CreekConfig(),
            method="threads",
            rebuild=False,
        )

    assert failed_titles, "the injected write failure never fired"
    assert summary.threads_detected == 2
    assert summary.threads_written == 1

    pages = _thread_pages(vault)
    assert len(pages) == 1
    surviving = str(frontmatter.load(pages[0]).metadata.get("title", ""))
    assert surviving and surviving not in failed_titles

    linked: list[Path] = []
    unlinked: list[Path] = []
    for path in _fragment_files(vault):
        links = [
            str(link) for link in frontmatter.load(path).metadata.get("threads", [])
        ]
        for link in links:
            assert link == f"[[{surviving}]]", (
                f"{path.name} cites {link!r}, but the only thread page on disk "
                f"is {surviving!r} — that is a dangling wikilink"
            )
        (linked if links else unlinked).append(path)

    assert len(linked) == 3
    assert len(unlinked) == 3
    assert summary.member_fragments_updated == 3
    for path in unlinked:
        assert path.read_bytes() == before[path], (
            f"{path.name} belongs only to the failed thread and must not have "
            f"been rewritten at all"
        )


def test_link_threads_reports_a_page_that_failed_to_write(tmp_path: Path) -> None:
    """A thread page the disk refused is counted, never silently dropped (#2125).

    ``_materialise_link_models`` logs and skips an ``OSError``; before #2125
    that was visible only in the log, so a status reader saw ``ok``.
    """
    from unittest.mock import patch

    vault = tmp_path / "vault"
    _thread_corpus(vault)

    with patch(
        "creek.link.link_engine.VaultWriter.write_thread",
        side_effect=OSError("disk full"),
    ):
        summary = run_link(
            vault_path=vault,
            config=CreekConfig(),
            method="threads",
            rebuild=False,
        )

    assert summary.threads_detected == 1
    assert summary.threads_written == 0
    assert summary.skipped_materialisation == 1
    assert _thread_pages(vault) == []


def test_link_threads_with_no_vector_at_all_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Threads join on similarity only: no vector, no pass (#2159).

    The frequency-only fallback that used to run here is deleted, so a pass
    with nothing to compare is refused as the embedding model being
    unavailable, and nothing is written.
    """
    from creek.link.embeddings import EmbeddingModelUnavailableError

    monkeypatch.setattr(
        link_engine,
        "_load_or_compute_embeddings",
        lambda **_kwargs: link_engine.EmbeddingPass(
            vectors={}, computed=0, reused=0, persisted=0
        ),
    )
    vault = tmp_path / "vault"
    _thread_corpus(vault)

    with pytest.raises(EmbeddingModelUnavailableError):
        run_link(
            vault_path=vault, config=CreekConfig(), method="threads", rebuild=False
        )

    assert _thread_pages(vault) == []
