"""Whole-corpus passes cost what changed, not what exists (#2201, #1790).

A second ``classify`` pass over an unchanged vault used to re-open and
re-parse every fragment, and every ``link`` stage started from a list holding
every fragment's model, body and raw frontmatter, then walked the corpus a
second time for the naming bodies. The sidecar index (#2199) now answers
"what is there and what changed", so:

* a whole-corpus classify pass opens only the fragments the index reports as
  unclassified or changed since the last completed pass (plus the few files
  that are not fragments, so an unreadable one is still reported);
* the link stages build their working set from index rows and read a body
  only where a naming prompt shows it, one file at a time;
* ``force`` and ``retier`` widen the query to every row, without a parse walk.

Opens are counted with an audit hook on ``open`` events, so every way of
reading a file (``frontmatter.load``, ``Path.read_text``, ``codecs.open``) is
seen, and nothing in the engines is patched to count.
"""

from __future__ import annotations

import os
import sys
import threading
import tracemalloc
from contextlib import contextmanager
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Final

import frontmatter
import pytest

from creek.classify.classify_engine import run_classify, tier_without_classifying
from creek.classify.llm.completion import Completion
from creek.classify.pass_scope import read_watermark, watermark_path
from creek.config import CreekConfig
from creek.link import link_engine
from creek.link.cluster_names import ClusterNamer, NamingRoute
from creek.link.link_engine import EmbeddingPass, LinkSummary, run_link
from creek.models import (
    Fragment,
    FragmentSource,
    Frequency,
    FrequencyClassification,
    PrivacyTier,
    SourcePlatform,
)
from creek.time import LA_TZ, effective_authored_at
from creek.vault.index import SKELETON_FIELDS, open_index
from creek.vault.reader import try_load_fragment
from tests.canned_model import CannedProvider, install_canned_provider
from tests.helpers import write_fragment_file

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence
    from pathlib import Path

    from creek.classify.classify_engine import ClassifySummary

_SEEDED: Final[int] = 5_000
"""The corpus the no-op passes run over (the issue's acceptance size)."""

_FRAGMENTS_DIR: Final[str] = "01-Fragments"


class _OpenCounter:
    """Records every ``open`` of a ``.md`` file under one watched folder.

    One audit hook for the whole process (hooks cannot be removed), inert
    until :func:`fragment_opens` points it at a folder.
    """

    def __init__(self) -> None:
        self.root: str | None = None
        self.opened: list[str] = []
        self._lock = threading.Lock()

    def __call__(self, event: str, args: tuple[object, ...]) -> None:
        """Record an ``open`` of a watched markdown file."""
        root = self.root
        if root is None or event != "open" or not args:
            return
        target = args[0]
        if isinstance(target, bytes):
            target = os.fsdecode(target)
        if (
            isinstance(target, str)
            and target.startswith(root)
            and target.endswith(".md")
        ):
            with self._lock:
                self.opened.append(target)


_COUNTER = _OpenCounter()
sys.addaudithook(_COUNTER)


@contextmanager
def fragment_opens(vault: Path) -> Iterator[list[str]]:
    """Collect the fragment files opened under *vault* inside the block."""
    _COUNTER.opened = []
    _COUNTER.root = str(vault / _FRAGMENTS_DIR)
    try:
        yield _COUNTER.opened
    finally:
        _COUNTER.root = None


def _template() -> str:
    """Return one stamped, tiered, tagless fragment file with placeholders."""
    fragment = Fragment(
        id="__ID__",
        title="Seeded fragment __N__",
        source=FragmentSource(platform=SourcePlatform.MARKDOWN),
        privacy_tier=PrivacyTier.OPEN,
        frequency=FrequencyClassification(primary=Frequency.F5),
        ingested=datetime(2026, 1, 1, 9, 0, tzinfo=LA_TZ),
    )
    metadata = fragment.model_dump(mode="json")
    metadata["classification_method"] = "llm"
    return frontmatter.dumps(
        frontmatter.Post(content="A plain seeded body, __N__.", **metadata)
    )


_AN_HOUR_AGO_NS: Final[int] = 3_600 * 1_000_000_000


def _age(path: Path) -> None:
    """Move *path*'s modification time an hour back: it was written earlier.

    Written in the same filesystem clock tick as a pass's start, a file is
    re-opened by that pass's successor (the safe direction); ageing it pins
    the tests to the ordinary case instead of to how fast the test runs.
    """
    mtime_ns = path.stat().st_mtime_ns - _AN_HOUR_AGO_NS
    os.utime(path, ns=(mtime_ns, mtime_ns))


def _seed(
    vault: Path, count: int, *, folder: str = "Notes", aged: bool = True
) -> list[Path]:
    """Write *count* settled fragments: nothing a classify pass would change."""
    directory = vault / _FRAGMENTS_DIR / folder
    directory.mkdir(parents=True, exist_ok=True)
    template = _template()
    paths = []
    for index in range(count):
        fid = f"frag-seed{index:06d}"
        path = directory / f"{fid}.md"
        text = template.replace("__ID__", fid).replace("__N__", str(index))
        path.write_text(text + "\n", encoding="utf-8")
        if aged:
            _age(path)
        paths.append(path)
    return paths


def _classify(vault: Path, **flags: bool) -> ClassifySummary:
    """Run a whole-corpus ``llm`` pass with default config."""
    return run_classify(
        vault_path=vault,
        config=CreekConfig(),
        method="llm",
        force=flags.get("force", False),
        retier=flags.get("retier", False),
    )


@pytest.fixture
def canned(monkeypatch: pytest.MonkeyPatch) -> CannedProvider:
    """A reachable classification model answering canned verdicts."""
    return install_canned_provider(monkeypatch, CannedProvider())


@pytest.mark.usefixtures("canned")
class TestClassifyOpensOnlyWhatChanged:
    """A whole-corpus classify pass asks the index which files to open."""

    def test_a_noop_pass_over_5000_settled_fragments_opens_none(
        self, tmp_path: Path
    ) -> None:
        """The second pass over an unchanged vault opens no fragment file."""
        vault = tmp_path / "vault"
        _seed(vault, _SEEDED)
        first = _classify(vault)

        with fragment_opens(vault) as opened:
            second = _classify(vault)

        assert opened == []
        assert first.total == _SEEDED
        assert second == first

    def test_only_new_and_changed_fragments_are_opened(self, tmp_path: Path) -> None:
        """A fragment edited, and one added, are the only files the pass opens."""
        vault = tmp_path / "vault"
        settled = _seed(vault, 30)
        _classify(vault)
        edited = settled[7]
        edited.write_text(
            edited.read_text(encoding="utf-8") + "Now about #kilns.\n",
            encoding="utf-8",
        )
        (added,) = _seed(vault, 1, folder="Later", aged=False)

        with fragment_opens(vault) as opened:
            summary = _classify(vault)

        # Read by the index refresh, by the pass, and by the upkeep of a write.
        assert set(opened) == {str(edited), str(added)}
        assert summary.total == 31
        assert summary.preserved_llm == 31
        assert summary.tags_extracted == 1
        assert "kilns" in frontmatter.load(str(edited)).metadata["tags"]

    def test_an_unclassified_fragment_is_classified_and_then_left(
        self, tmp_path: Path
    ) -> None:
        """An unstamped fragment is opened, stamped, and not opened again."""
        vault = tmp_path / "vault"
        _seed(vault, 10)
        _classify(vault)
        fresh = write_fragment_file(
            vault=vault,
            fragment=Fragment(
                id="frag-fresh0001",
                title="An unclassified note",
                source=FragmentSource(platform=SourcePlatform.MARKDOWN),
                privacy_tier=PrivacyTier.OPEN,
            ),
            body="Something new to classify.",
        )

        with fragment_opens(vault) as opened:
            summary = _classify(vault)
        assert str(fresh) in opened
        assert summary.classified == 1
        assert frontmatter.load(str(fresh)).metadata["classification_method"] == "llm"

        _age(fresh)  # time passes; the index re-reads it before the count
        with open_index(vault) as index:
            index.refresh()
        with fragment_opens(vault) as opened:
            _classify(vault)
        assert opened == []

    @pytest.mark.parametrize("flag", ["force", "retier"])
    def test_force_and_retier_widen_the_query_to_every_fragment(
        self, tmp_path: Path, flag: str
    ) -> None:
        """Each flag still visits the whole corpus, as before #2201."""
        vault = tmp_path / "vault"
        paths = _seed(vault, 12)
        _classify(vault)

        with fragment_opens(vault) as opened:
            _classify(vault, **{flag: True})

        assert {str(path) for path in paths} <= set(opened)

    def test_an_unreadable_file_is_reported_on_every_pass(self, tmp_path: Path) -> None:
        """A file the index cannot read is opened, and reported, each time."""
        vault = tmp_path / "vault"
        _seed(vault, 5)
        broken = vault / _FRAGMENTS_DIR / "Notes" / "broken.md"
        broken.write_text("---\ntitle: [unclosed\n---\nbody\n", encoding="utf-8")

        first = _classify(vault)
        with fragment_opens(vault) as opened:
            second = _classify(vault)

        assert opened == [str(broken)]
        assert len(first.errors) == len(second.errors) == 1

    def test_a_scoped_pass_does_not_settle_the_rest(self, tmp_path: Path) -> None:
        """A ``fragment_ids`` pass leaves the next whole pass a full visit."""
        vault = tmp_path / "vault"
        paths = _seed(vault, 6)
        run_classify(
            vault_path=vault,
            config=CreekConfig(),
            method="llm",
            force=False,
            fragment_ids=["frag-seed000000"],
        )

        with fragment_opens(vault) as opened:
            _classify(vault)

        assert {str(path) for path in paths} <= set(opened)

    def test_the_refusal_tier_pass_asks_the_index_too(self, tmp_path: Path) -> None:
        """``tier_without_classifying`` opens only what a pass would."""
        vault = tmp_path / "vault"
        _seed(vault, 8)
        _classify(vault)

        with fragment_opens(vault) as opened:
            tier_without_classifying(vault_path=vault, force=False)

        assert opened == []


def _embeddings(vault: Path) -> LinkSummary:
    """Run the embeddings bulk pass on the conftest's mocked local model."""
    return run_link(
        vault_path=vault, config=CreekConfig(), method="embeddings", rebuild=False
    )


class TestLinkReadsTheIndex:
    """The link stages take metadata from the index, never a corpus walk."""

    def test_a_noop_embeddings_pass_over_5000_fragments_opens_none(
        self, tmp_path: Path
    ) -> None:
        """The second pass reuses every vector without opening a fragment."""
        vault = tmp_path / "vault"
        _seed(vault, _SEEDED)
        first = _embeddings(vault)

        with fragment_opens(vault) as opened:
            second = _embeddings(vault)

        assert opened == []
        assert first.fragment_count == second.fragment_count == _SEEDED
        assert second.fragments_embedded == 0
        assert second.similarity_edges == first.similarity_edges


class _FakeNamer:
    """Names every cluster ``Kiln Firing``; records each prompt."""

    is_cloud = False
    available = True
    model = "fake"

    def __init__(self) -> None:
        self.prompts: list[str] = []

    def complete(self, prompt: str, **_kwargs: object) -> Completion:
        """Record *prompt* and answer a fixed name."""
        self.prompts.append(prompt)
        return Completion(text="Kiln Firing")


def _namer(provider: _FakeNamer) -> ClusterNamer:
    """A namer over one local fake route."""
    return ClusterNamer.of(NamingRoute(provider=provider, provider_name="ollama"))


_TOPICS: Final[int] = 5
"""Distinct one-hot topics the stubbed vectors spread the corpus over."""


def _topic_vectors(
    *, fragments: Sequence[Fragment], **_kwargs: object
) -> EmbeddingPass:
    """Give each fragment its topic's one-hot vector, by id suffix."""
    vectors = {}
    for fragment in fragments:
        topic = int(fragment.id[-6:]) % _TOPICS
        vectors[fragment.id] = [float(axis == topic) for axis in range(_TOPICS)]
    return EmbeddingPass(vectors=vectors, computed=0, reused=0, persisted=0)


def _clustered_vault(vault: Path, count: int, body: str) -> None:
    """Write *count* fragments a day apart, every body *body*."""
    (vault / "00-Creek-Meta").mkdir(parents=True, exist_ok=True)
    start = datetime(2026, 3, 1, 9, 0, tzinfo=LA_TZ)
    for index in range(count):
        write_fragment_file(
            vault=vault,
            fragment=Fragment(
                id=f"frag-clus{index:06d}",
                title=f"Kiln note {index}",
                source=FragmentSource(platform=SourcePlatform.MARKDOWN),
                privacy_tier=PrivacyTier.OPEN,
                authored_at=start + timedelta(hours=index),
                frequency=FrequencyClassification(primary=Frequency.F5),
            ),
            body=body,
            method="llm",
        )


def _cluster_pass(vault: Path, method: str, namer: ClusterNamer) -> LinkSummary:
    """Run one eddies or threads pass with *namer*."""
    return run_link(
        vault_path=vault,
        config=CreekConfig(),
        method=method,
        rebuild=False,
        namer=namer,
    )


@pytest.fixture
def topic_vectors(monkeypatch: pytest.MonkeyPatch) -> None:
    """Deterministic, clustered vectors for every link pass in the test."""
    monkeypatch.setattr(link_engine, "_load_or_compute_embeddings", _topic_vectors)


@pytest.mark.usefixtures("topic_vectors")
class TestClusterStages:
    """Eddies and threads: index rows in, one body at a time, no second walk."""

    @pytest.mark.parametrize("method", ["eddies", "threads"])
    def test_a_noop_cluster_pass_opens_no_fragment(
        self, tmp_path: Path, method: str
    ) -> None:
        """Once pages and stamps landed, the next pass opens nothing."""
        vault = tmp_path / "vault"
        _clustered_vault(vault, 40, "A short body about the kiln.")
        provider = _FakeNamer()
        first = _cluster_pass(vault, method, _namer(provider))
        assert first.member_fragments_updated > 0
        asked = len(provider.prompts)

        with fragment_opens(vault) as opened:
            second = _cluster_pass(vault, method, _namer(provider))

        assert opened == []
        assert second.member_fragments_updated == 0
        assert len(provider.prompts) == asked

    @pytest.mark.parametrize("method", ["eddies", "threads"])
    def test_the_pass_never_walks_the_corpus(
        self, tmp_path: Path, method: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """No ``iter_vault_fragments`` walk at all: neither load nor bodies."""
        vault = tmp_path / "vault"
        _clustered_vault(vault, 20, "A short body about the kiln.")
        walks: list[Path] = []
        monkeypatch.setattr(
            link_engine,
            "iter_vault_fragments",
            lambda root: walks.append(root) or [],
            raising=False,
        )

        _cluster_pass(vault, method, _namer(_FakeNamer()))

        assert walks == []

    def test_each_naming_prompt_reads_only_the_members_it_shows(
        self, tmp_path: Path
    ) -> None:
        """Bodies are opened per shown member, never for the whole corpus."""
        vault = tmp_path / "vault"
        _clustered_vault(vault, 40, "A short body about the kiln.")
        with open_index(vault):
            pass  # built before the count: index upkeep is not the pass's read

        provider = _FakeNamer()
        with fragment_opens(vault) as opened:
            summary = _cluster_pass(vault, "eddies", _namer(provider))

        rewrites = summary.member_fragments_updated
        shown = sum(prompt.count("Note ") for prompt in provider.prompts)
        assert provider.prompts
        # One read per excerpt shown; a rewrite re-reads its member, and the
        # index upkeep after the write reads it once more.
        assert len(opened) <= shown + 2 * rewrites
        assert "A short body about the kiln." in provider.prompts[0]


def _peak_bytes(vault: Path, method: str) -> int:
    """Return the traced heap peak of one cluster pass over *vault*."""
    tracemalloc.start()
    try:
        tracemalloc.reset_peak()
        _cluster_pass(vault, method, _namer(_FakeNamer()))
        _current, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    return peak


@pytest.mark.usefixtures("topic_vectors")
@pytest.mark.parametrize("method", ["eddies", "threads"])
def test_link_memory_per_fragment_excludes_body_size(
    tmp_path: Path, method: str
) -> None:
    """Growing every body by 40 KB barely moves the pass's peak.

    Before #2201 the pass held every body at once (the load list, then the
    naming loader's dict), so the peak grew by about ``count x 40 KB``.
    """
    count = 150
    small, large = tmp_path / "small", tmp_path / "large"
    _clustered_vault(small, count, "kiln " * 20)
    _clustered_vault(large, count, "kiln " * 8_000)
    for vault in (small, large):
        with open_index(vault):
            pass  # the index build is upkeep, measured by its own tests

    grown = _peak_bytes(large, method) - _peak_bytes(small, method)

    all_bodies = count * (len("kiln " * 8_000) - len("kiln " * 20))
    assert grown < all_bodies // 10


_NAIVE_MEMBER: Final[str] = """---
type: fragment
id: frag-naive000001
title: A hand-written note
source:
  platform: discord
  channel: kiln-room
  interlocutor: Ada
privacy_tier: personal
authored_at: 2026-03-08 01:30:00
ingested: 2026-03-09 12:00:00
created: 2026-03-09 12:00:00
frequency:
  primary: F5
parent_id: frag-parent00001
child_ids: [frag-child000001, frag-child000002]
level: section
threads: ["[[Old Thread]]"]
operator_note: keep me
classification_method: manual
---
A body the link pass must carry through untouched.
"""


def test_a_skeleton_carries_every_field_the_link_stages_read(
    tmp_path: Path,
) -> None:
    """The index row validates back to the file's values, ``tzinfo`` included."""

    vault = tmp_path / "vault"
    path = vault / _FRAGMENTS_DIR / "Notes" / "frag-naive000001.md"
    path.parent.mkdir(parents=True)
    path.write_text(_NAIVE_MEMBER, encoding="utf-8")
    loaded = try_load_fragment(path)
    assert loaded is not None

    with open_index(vault) as index:
        row = index.get("frag-naive000001")
    assert row is not None
    skeleton = row.as_fragment()

    file_fragment = loaded[0]
    assert skeleton.model_dump(include=SKELETON_FIELDS) == file_fragment.model_dump(
        include=SKELETON_FIELDS
    )
    assert skeleton.ingested.tzinfo is file_fragment.ingested.tzinfo is LA_TZ
    assert effective_authored_at(skeleton) == effective_authored_at(file_fragment)
    assert "A body" not in row.skeleton


@pytest.mark.usefixtures("topic_vectors")
def test_a_member_rewrite_writes_what_a_full_load_wrote(tmp_path: Path) -> None:
    """Stamping the re-read file gives the bytes stamping the full load gave."""

    vault = tmp_path / "vault"
    _clustered_vault(vault, 12, "A short body about the kiln.")
    member = vault / _FRAGMENTS_DIR / "Notes" / "frag-naive000001.md"
    text = _NAIVE_MEMBER.replace("2026-03-08 01:30:00", "2026-03-01 15:00:00")
    text = text.replace("platform: discord", "platform: markdown")
    member.write_text(text, encoding="utf-8")
    before = try_load_fragment(member)
    assert before is not None

    summary = _cluster_pass(vault, "threads", _namer(_FakeNamer()))

    fragment, body, raw = before
    threads = frontmatter.load(str(member)).metadata["threads"]
    assert summary.member_fragments_updated > 0
    assert threads != ["[[Old Thread]]"]
    metadata = raw.copy()
    metadata.update(
        fragment.model_copy(update={"threads": threads}).model_dump(mode="json")
    )
    post = frontmatter.Post(content=body)
    post.metadata.update(metadata)
    assert member.read_text(encoding="utf-8") == frontmatter.dumps(post)


@pytest.mark.parametrize(
    "recorded",
    [
        "not json",
        "[1, 2]",
        '{"modified_after_ns": "soon"}',
        '{"modified_after_ns": true}',
    ],
)
def test_an_untrustworthy_watermark_means_a_full_pass(
    tmp_path: Path, recorded: str
) -> None:
    """A malformed record is no watermark: the next pass opens everything."""
    vault = tmp_path / "vault"
    vault.mkdir()
    path = watermark_path(vault)
    path.parent.mkdir(parents=True)
    path.write_text(recorded, encoding="utf-8")

    assert read_watermark(vault) is None


def test_a_row_whose_file_moved_on_is_not_rewritten(tmp_path: Path) -> None:
    """A stamp that no longer matches the file yields no fingerprint to write by."""
    (path,) = _seed(tmp_path / "vault", 1)
    stamp = path.stat()

    assert link_engine._fingerprint_of(path, (stamp.st_mtime_ns, stamp.st_size))
    assert link_engine._fingerprint_of(path, (stamp.st_mtime_ns + 1, 0)) is None
