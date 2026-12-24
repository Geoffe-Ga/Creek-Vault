"""The embeddings bulk pass writes each vector a bounded number of times (#2193).

Each checkpoint used to rewrite the whole cache — every row gathered so far —
so a cold pass over N fragments in batches of B wrote ``B + 2B + ... + N``
rows, which grows with N². The pass now appends each checkpoint as its own
small parquet beside the cache and folds them into the cache once, at the end,
so the rows written stay linear in N while an interrupted pass still resumes
from its last checkpoint.

A warm pass that embedded nothing and saw no fragment added, removed,
re-parented or re-tiered reuses the similarity-edge count the last pass
persisted beside the cache instead of re-scanning every pair.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any, Final
from unittest.mock import MagicMock, patch

import numpy as np
import pyarrow.parquet as pq
import pytest

from creek.config import CreekConfig
from creek.link import link_engine
from creek.link.edge_memo import edge_memo_path
from creek.link.embeddings import (
    EmbeddingLinker,
    cache_checkpoint_files,
    cache_contains_fragment_ids,
    delete_embeddings_cache,
    embeddings_cache_path,
    purge_fragment_ids_from_cache,
)
from creek.link.link_engine import run_link
from creek.link.thread_windows import threads_memo_path
from creek.link.threads import ThreadDetector
from creek.models import Fragment, FragmentSource, PrivacyTier, SourcePlatform
from creek.purge.engine import PurgeEngine
from tests.helpers import write_fragment_file
from tests.pool_support import fake_vector

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path

_DIMS: Final[int] = 8
_FRAGMENTS: Final[int] = 8


class _KilledError(BaseException):
    """Stands in for a ``SIGKILL``: nothing the pass catches runs after it."""


class _InterruptedError(RuntimeError):
    """An ordinary failure the pass sees and re-raises."""


def _write(
    vault: Path,
    index: int,
    *,
    tier: PrivacyTier = PrivacyTier.OPEN,
    parent_id: str | None = None,
) -> None:
    """Write fragment *index* into *vault*."""
    write_fragment_file(
        vault=vault,
        fragment=Fragment(
            id=f"frag-io-{index:04d}",
            title=f"Bounded write fragment {index}",
            source=FragmentSource(platform=SourcePlatform.MARKDOWN),
            privacy_tier=tier,
            parent_id=parent_id,
        ),
        body=f"body {index}",
    )


def _vault(tmp_path: Path, count: int = _FRAGMENTS, name: str = "vault") -> Path:
    """Return a vault of *count* OPEN fragments."""
    vault = tmp_path / name
    for index in range(count):
        _write(vault, index)
    return vault


class _LocalModel:
    """A sentence-transformer double that can die on its *fail_on*-th encode."""

    def __init__(
        self,
        fail_on: int | None = None,
        error: type[BaseException] = _KilledError,
    ) -> None:
        self.fail_on = fail_on
        self.error = error
        self.encoded: list[list[str]] = []

    def encode(self, sentences: str | list[str], **_kwargs: object) -> np.ndarray:
        batch = [sentences] if isinstance(sentences, str) else list(sentences)
        if self.fail_on is not None and len(self.encoded) + 1 == self.fail_on:
            raise self.error
        self.encoded.append(batch)
        array = np.asarray([fake_vector(text, _DIMS) for text in batch], np.float32)
        return array[0] if isinstance(sentences, str) else array


def _patched(model: _LocalModel) -> Any:
    """Install *model* as the loaded sentence-transformer."""
    return patch(
        "creek.link.embeddings._load_sentence_transformer",
        return_value=MagicMock(encode=model.encode),
    )


def _link(
    vault: Path,
    model: _LocalModel | None = None,
    config: CreekConfig | None = None,
    method: str = "embeddings",
) -> link_engine.LinkSummary:
    """Run the *method* bulk pass with *model* (a fresh one by default)."""
    with _patched(model or _LocalModel()):
        return run_link(
            vault_path=vault,
            config=config or CreekConfig(),
            method=method,
            rebuild=False,
        )


def _cache(vault: Path) -> dict[str, tuple[str, str, tuple[float, ...]]]:
    """Return the on-disk cache as id -> (hash, model, vector), order-free."""
    rows = pq.read_table(embeddings_cache_path(vault)).to_pylist()
    return {
        row["fragment_id"]: (
            row["content_hash"],
            row["model_name"],
            tuple(row["embedding"]),
        )
        for row in rows
    }


@pytest.fixture
def rows_written(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """Record the row count of every parquet table the pass writes."""
    written: list[int] = []
    real = pq.write_table

    def _spy(table: Any, where: Any, **kwargs: Any) -> None:
        written.append(table.num_rows)
        real(table, where, **kwargs)

    monkeypatch.setattr(pq, "write_table", _spy)
    return written


@pytest.fixture
def scans(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """Record every all-pairs scan the pass runs, by its result."""
    counted: list[int] = []
    real = EmbeddingLinker.count_resonances

    def _spy(self: EmbeddingLinker, *args: Any, **kwargs: Any) -> int:
        result = real(self, *args, **kwargs)
        counted.append(result)
        return result

    monkeypatch.setattr(EmbeddingLinker, "count_resonances", _spy)
    return counted


def _batch(monkeypatch: pytest.MonkeyPatch, size: int) -> None:
    """Set the pass's checkpoint batch to *size* fragments."""
    monkeypatch.setattr(link_engine, "EMBEDDING_CHECKPOINT_BATCH", size)


class TestBoundedWrites:
    """A cold pass writes O(N) rows, however many checkpoints it takes."""

    def test_a_cold_pass_writes_each_row_a_bounded_number_of_times(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rows_written: list[int]
    ) -> None:
        """Eight one-fragment checkpoints write 8 + 8 rows, not 1 + 2 + ... + 8."""
        _batch(monkeypatch, 1)
        vault = _vault(tmp_path)

        summary = _link(vault)

        assert summary.fragments_embedded == _FRAGMENTS
        assert summary.vectors_persisted == _FRAGMENTS
        assert sum(rows_written) == 2 * _FRAGMENTS

    def test_the_folded_cache_is_one_file_with_no_checkpoint_left(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A finished pass leaves only the cache an older reader expects."""
        _batch(monkeypatch, 3)
        vault = _vault(tmp_path)

        _link(vault)

        cache = embeddings_cache_path(vault)
        assert cache_checkpoint_files(cache) == []
        assert len(_cache(vault)) == _FRAGMENTS
        assert len(EmbeddingLinker(config=CreekConfig().embeddings).load_cache(cache))

    def test_split_and_single_batch_passes_agree(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Checkpointing changes how the rows are written, never what or the edges."""
        split, whole = _vault(tmp_path, name="split"), _vault(tmp_path, name="whole")
        _batch(monkeypatch, 3)
        split_summary = _link(split)
        _batch(monkeypatch, 1000)
        whole_summary = _link(whole)

        assert _cache(split) == _cache(whole)
        assert split_summary.similarity_edges == whole_summary.similarity_edges
        assert split_summary.similarity_edges > 0


class TestResume:
    """An interrupted pass still resumes from its last checkpoint (#2173)."""

    def test_a_killed_pass_resumes_from_its_checkpoints(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A kill on the third batch re-embeds only what the kill left."""
        _batch(monkeypatch, 3)
        vault = _vault(tmp_path)
        with pytest.raises(_KilledError):
            _link(vault, _LocalModel(fail_on=3))
        assert len(cache_checkpoint_files(embeddings_cache_path(vault))) == 2
        resumed = _LocalModel()

        summary = _link(vault, resumed)

        assert [len(batch) for batch in resumed.encoded] == [_FRAGMENTS - 6]
        assert summary.vectors_persisted == _FRAGMENTS
        assert cache_checkpoint_files(embeddings_cache_path(vault)) == []
        reference = _vault(tmp_path, name="reference")
        _link(reference)
        assert _cache(vault) == _cache(reference)

    def test_an_ordinary_failure_folds_what_it_finished_into_the_cache(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A failure the pass sees leaves every finished batch in the cache file."""
        _batch(monkeypatch, 3)
        vault = _vault(tmp_path)

        with pytest.raises(_InterruptedError):
            _link(vault, _LocalModel(fail_on=3, error=_InterruptedError))

        assert len(_cache(vault)) == 6
        assert cache_checkpoint_files(embeddings_cache_path(vault)) == []

    def test_a_later_checkpoint_wins_over_an_older_cache_row(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A checkpoint a fold failed to clear is read once, not twice."""
        _batch(monkeypatch, 3)
        vault = _vault(tmp_path)
        with pytest.raises(_KilledError):
            _link(vault, _LocalModel(fail_on=3))
        cache = embeddings_cache_path(vault)
        stale = {path: path.read_bytes() for path in cache_checkpoint_files(cache)}
        _link(vault)
        for path, raw in stale.items():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(raw)
        resumed = _LocalModel()

        summary = _link(vault, resumed)

        assert resumed.encoded == []
        assert summary.vectors_persisted == _FRAGMENTS
        assert len(pq.read_table(cache)) == _FRAGMENTS

    def test_a_checkpoint_write_failure_does_not_stop_the_pass(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Losing a checkpoint costs only resume progress, never the pass."""
        _batch(monkeypatch, 3)
        vault = _vault(tmp_path)

        def _refuse(*_args: object, **_kwargs: object) -> int:
            raise PermissionError

        monkeypatch.setattr(EmbeddingLinker, "save_cache_checkpoint", _refuse)

        summary = _link(vault)

        assert summary.vectors_persisted == _FRAGMENTS
        assert "PermissionError" in caplog.text

    def test_rebuild_discards_checkpoints_too(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``--rebuild`` recomputes everything, checkpointed rows included."""
        _batch(monkeypatch, 3)
        vault = _vault(tmp_path)
        with pytest.raises(_KilledError):
            _link(vault, _LocalModel(fail_on=3))
        model = _LocalModel()

        with _patched(model):
            run_link(
                vault_path=vault,
                config=CreekConfig(),
                method="embeddings",
                rebuild=True,
            )

        assert sum(len(batch) for batch in model.encoded) == _FRAGMENTS
        assert cache_checkpoint_files(embeddings_cache_path(vault)) == []


class TestErasureSeesCheckpoints:
    """Every erasure path reaches a vector a checkpoint holds."""

    @pytest.fixture
    def checkpointed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> Iterator[Path]:
        """Return the cache path of a vault killed after two checkpoints."""
        _batch(monkeypatch, 3)
        vault = _vault(tmp_path)
        with pytest.raises(_KilledError):
            _link(vault, _LocalModel(fail_on=3))
        yield embeddings_cache_path(vault)

    def test_containment_reads_the_checkpoints(self, checkpointed: Path) -> None:
        """A row held only by a checkpoint is still in the cache."""
        assert not checkpointed.exists()
        assert cache_contains_fragment_ids(checkpointed, ["frag-io-0004"])
        assert not cache_contains_fragment_ids(checkpointed, ["frag-io-0007"])

    def test_a_scoped_purge_scrubs_the_checkpoints(self, checkpointed: Path) -> None:
        """The purge removes the row from the checkpoint that holds it."""
        assert purge_fragment_ids_from_cache(checkpointed, ["frag-io-0004"]) == 1
        assert not cache_contains_fragment_ids(checkpointed, ["frag-io-0004"])
        assert cache_contains_fragment_ids(checkpointed, ["frag-io-0003"])

    def test_a_dry_run_purge_counts_without_scrubbing(self, checkpointed: Path) -> None:
        """A dry run reports the checkpointed row and leaves it."""
        removed = purge_fragment_ids_from_cache(
            checkpointed, ["frag-io-0004"], dry_run=True
        )

        assert removed == 1
        assert cache_contains_fragment_ids(checkpointed, ["frag-io-0004"])

    def test_deleting_the_cache_deletes_its_checkpoints(
        self, checkpointed: Path
    ) -> None:
        """A whole-cache delete counts and removes the checkpointed rows."""
        assert delete_embeddings_cache(checkpointed, dry_run=True) == 6
        assert len(cache_checkpoint_files(checkpointed)) == 2

        assert delete_embeddings_cache(checkpointed) == 6

        assert cache_checkpoint_files(checkpointed) == []
        assert not cache_contains_fragment_ids(checkpointed, ["frag-io-0000"])

    def test_a_checkpoint_never_keeps_a_withdrawn_fragment(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A checkpoint written after a withdrawal leaves that fragment out."""
        _batch(monkeypatch, 3)
        vault = _vault(tmp_path)
        log = vault / "00-Creek-Meta" / "Processing-Log" / "provenance.jsonl"
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text('{"id": "frag-io-0001", "type": "withdrawal"}\n')
        with pytest.raises(_KilledError):
            _link(vault, _LocalModel(fail_on=2))

        assert not cache_contains_fragment_ids(
            embeddings_cache_path(vault), ["frag-io-0001"]
        )
        assert cache_contains_fragment_ids(
            embeddings_cache_path(vault), ["frag-io-0002"]
        )

    @pytest.mark.parametrize("scoped", [True, False], ids=["scoped", "whole-cache"])
    def test_erasure_deletes_the_edge_memo_and_the_next_pass_rescans(
        self, tmp_path: Path, scans: list[int], scoped: bool
    ) -> None:
        """The memo's digest covered the erased ids, so it goes with them (#2280)."""
        vault = _vault(tmp_path)
        _link(vault)
        cache = embeddings_cache_path(vault)
        memo = edge_memo_path(cache)
        assert memo.is_file()

        if scoped:
            assert purge_fragment_ids_from_cache(cache, ["frag-io-0001"]) == 1
        else:
            assert delete_embeddings_cache(cache) == _FRAGMENTS

        assert not memo.exists()
        _link(vault)
        assert len(scans) == 2

    def test_erasing_a_fragment_with_no_vector_deletes_the_memo(
        self, tmp_path: Path
    ) -> None:
        """The digest covers every loaded fragment, not only the embedded ones."""
        vault = _vault(tmp_path)
        _link(vault)
        cache = embeddings_cache_path(vault)

        assert purge_fragment_ids_from_cache(cache, ["frag-io-unembedded"]) == 0

        assert not edge_memo_path(cache).exists()

    def test_a_cache_already_gone_does_not_keep_its_memo(self, tmp_path: Path) -> None:
        """An operator who deleted the parquet by hand still gets the memo erased."""
        vault = _vault(tmp_path)
        _link(vault)
        cache = embeddings_cache_path(vault)
        cache.unlink()

        assert delete_embeddings_cache(cache) == 0

        assert not edge_memo_path(cache).exists()

    def test_a_dry_run_erasure_leaves_the_memo(self, tmp_path: Path) -> None:
        """A preview changes nothing on disk."""
        vault = _vault(tmp_path)
        _link(vault)
        cache = embeddings_cache_path(vault)
        before = edge_memo_path(cache).read_bytes()

        purge_fragment_ids_from_cache(cache, ["frag-io-0001"], dry_run=True)
        delete_embeddings_cache(cache, dry_run=True)

        assert edge_memo_path(cache).read_bytes() == before

    def test_an_undeletable_memo_is_loud_and_never_blocks_the_vault_purge(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The whole-cache delete finishes and says what it left (#1480)."""
        vault = _vault(tmp_path)
        _link(vault)
        cache = embeddings_cache_path(vault)
        memo = edge_memo_path(cache)
        memo.unlink()
        memo.mkdir()

        assert delete_embeddings_cache(cache) == _FRAGMENTS

        assert not cache.exists()
        assert "link memo" in caplog.text

    def test_an_undeletable_memo_fails_a_scoped_purge(self, tmp_path: Path) -> None:
        """A scoped purge reports the shortfall rather than claiming completion."""
        vault = _vault(tmp_path)
        _link(vault)
        cache = embeddings_cache_path(vault)
        memo = edge_memo_path(cache)
        memo.unlink()
        memo.mkdir()

        with pytest.raises(OSError):
            purge_fragment_ids_from_cache(cache, ["frag-io-0001"])

        assert not cache_contains_fragment_ids(cache, ["frag-io-0001"])


class TestErasureClearsBothLinkMemos:
    """An erased fragment is in neither memo's digests afterwards (#2374)."""

    @pytest.mark.parametrize("scoped", [True, False], ids=["scoped", "whole-cache"])
    def test_erasure_deletes_the_thread_window_memo(
        self, tmp_path: Path, scoped: bool
    ) -> None:
        """The window keys cover the erased ids and vectors, so they go too."""
        vault = _vault(tmp_path)
        _link(vault, method="threads")
        cache = embeddings_cache_path(vault)
        memo = threads_memo_path(cache)
        assert memo.is_file()

        if scoped:
            purge_fragment_ids_from_cache(cache, ["frag-io-0001"], dry_run=True)
            assert memo.is_file()
            purge_fragment_ids_from_cache(cache, ["frag-io-0001"])
        else:
            delete_embeddings_cache(cache, dry_run=True)
            assert memo.is_file()
            delete_embeddings_cache(cache)

        assert not memo.exists()

    def test_one_stuck_memo_does_not_save_the_other(self, tmp_path: Path) -> None:
        """Both are tried, and the shortfall is still reported."""
        cache = embeddings_cache_path(_vault(tmp_path, count=1))
        edge_memo_path(cache).mkdir(parents=True)
        threads_memo_path(cache).write_text("{}")

        with pytest.raises(OSError):
            purge_fragment_ids_from_cache(cache, ["frag-io-0000"])

        assert not threads_memo_path(cache).exists()

    @pytest.mark.parametrize("erased", [True, False], ids=["erased", "undisturbed"])
    @pytest.mark.parametrize(
        ("method", "owner", "scan", "memo_path"),
        [
            ("embeddings", EmbeddingLinker, "count_resonances", edge_memo_path),
            ("threads", ThreadDetector, "detect_threads", threads_memo_path),
        ],
        ids=["edges", "threads"],
    )
    def test_an_erasure_during_the_scan_leaves_no_memo(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        method: str,
        owner: type,
        scan: str,
        memo_path: Callable[[Path], Path],
        erased: bool,
    ) -> None:
        """The pass lets the lock go to scan, so an erasure can land inside it."""
        vault = _vault(tmp_path)
        real = getattr(owner, scan)

        def scanning(*args: object, **kwargs: object) -> object:
            if erased:
                result = PurgeEngine(vault).purge_fragment("frag-io-0001")
                assert result.outcome_status == "complete"
            return real(*args, **kwargs)

        monkeypatch.setattr(owner, scan, scanning)
        _link(vault, method=method)

        assert memo_path(embeddings_cache_path(vault)).exists() is not erased


class TestWarmPassSkipsTheScan:
    """A pass with nothing new reuses the last pass's edge count."""

    def test_an_unchanged_vault_is_not_rescanned(
        self, tmp_path: Path, scans: list[int]
    ) -> None:
        """The second pass reports the same edges without a second scan."""
        vault = _vault(tmp_path)
        first = _link(vault)

        second = _link(vault)

        assert len(scans) == 1
        assert second.fragments_embedded == 0
        assert second.similarity_edges == first.similarity_edges > 0
        assert second.link_count == first.link_count

    @pytest.mark.parametrize(
        "change",
        ["added", "removed", "retiered", "reparented", "threshold", "window"],
    )
    def test_a_changed_input_rescans(
        self, tmp_path: Path, scans: list[int], change: str
    ) -> None:
        """Any input the count depends on forces the scan to run again."""
        vault = _vault(tmp_path)
        config = CreekConfig()
        _link(vault)
        if change == "added":
            _write(vault, _FRAGMENTS)
        elif change == "removed":
            next((vault / "01-Fragments").rglob("*.md")).unlink()
        elif change == "retiered":
            _write(vault, 0, tier=PrivacyTier.PERSONAL)
        elif change == "reparented":
            _write(vault, 1, parent_id="frag-io-0002")
        elif change == "threshold":
            config.embeddings.similarity_threshold = 0.5
        else:
            config.linking.hierarchy_sibling_skip_window = 7

        _link(vault, config=config)

        assert len(scans) == 2

    def test_a_pass_that_embedded_something_rescans(
        self, tmp_path: Path, scans: list[int]
    ) -> None:
        """A recomputed vector is a new input even when the ids are unchanged."""
        vault = _vault(tmp_path)
        _link(vault)
        embeddings_cache_path(vault).unlink()

        summary = _link(vault)

        assert summary.fragments_embedded == _FRAGMENTS
        assert len(scans) == 2

    @pytest.mark.parametrize(
        "memo",
        ["{not json", "[]", '{"version": 1}', '{"version": 0, "fingerprint": "x"}'],
    )
    def test_an_unreadable_memo_rescans(
        self, tmp_path: Path, scans: list[int], memo: str
    ) -> None:
        """A damaged or foreign memo is ignored, never trusted."""
        vault = _vault(tmp_path)
        _link(vault)
        edge_memo_path(embeddings_cache_path(vault)).write_text(memo)

        _link(vault)

        assert len(scans) == 2

    @pytest.mark.parametrize("edges", [-1, "12", True, None])
    def test_a_memo_with_a_bad_count_rescans(
        self, tmp_path: Path, scans: list[int], edges: object
    ) -> None:
        """A memo over the right inputs is still ignored when its count is not one."""
        vault = _vault(tmp_path)
        _link(vault)
        path = edge_memo_path(embeddings_cache_path(vault))
        memo = json.loads(path.read_text())
        memo["similarity_edges"] = edges
        path.write_text(json.dumps(memo))

        _link(vault)

        assert len(scans) == 2

    def test_the_memo_names_no_fragment(self, tmp_path: Path) -> None:
        """The memo holds a digest and a count, never an id or a title."""
        vault = _vault(tmp_path)
        _link(vault)

        memo = edge_memo_path(embeddings_cache_path(vault)).read_text()

        assert "frag-io" not in memo
        assert "Bounded write" not in memo

    def test_a_memo_write_failure_does_not_fail_the_pass(
        self, tmp_path: Path, scans: list[int]
    ) -> None:
        """Losing the memo costs one more scan next time, nothing else."""
        vault = _vault(tmp_path)
        edge_memo_path(embeddings_cache_path(vault)).mkdir(parents=True)

        first = _link(vault)
        second = _link(vault)

        assert first.similarity_edges == second.similarity_edges
        assert len(scans) == 2
