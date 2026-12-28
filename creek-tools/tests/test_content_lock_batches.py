"""A whole-vault pass lets a writer in between batches (#2202).

A classify or link pass used to hold the vault-wide content-mutation lock from
before its first read to after its last write, model round trips included, so
on a paced managed vault every journal save and upload was refused for the
length of the pass. Now the pass works in batches: it loads a batch under the
lock, lets go of it for the model calls (or the embed batch, or the pure
clustering), and takes it back to write, re-checking that each fragment is
still there and unchanged. Between batches it lets go again, and when it takes
the lock back it defers to any foreground writer already waiting.

Every concurrency test here is driven by events and by the lock's own waiter
count, never by sleeps: a writer is started while the pass holds the lock, the
test waits until that writer is registered as waiting, and the order in which
the two then run is asserted.
"""

from __future__ import annotations

import threading
from typing import TYPE_CHECKING, Any, Final

import frontmatter
import pytest

import creek.classify.classify_engine as classify_module
import creek.link.link_engine as link_module
from creek import _fslock
from creek.classify.classify_engine import run_classify
from creek.config import CreekConfig
from creek.link.embeddings import EmbeddingLinker
from creek.link.link_engine import run_link
from creek.models import Fragment, FragmentSource, SourcePlatform
from creek.vault.mutations import (
    ContentMutationHold,
    content_mutation_lock_path,
    hold_content_mutation,
)
from tests.helpers import write_fragment_file
from tests.test_link_engine import _embedded_eddy_fragments

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping
    from pathlib import Path

_WAIT_SECONDS: Final[float] = 10.0
"""Upper bound on any event wait; a correct run never comes near it."""


@pytest.fixture(autouse=True)
def _canned_model(monkeypatch: pytest.MonkeyPatch) -> object:
    """A reachable canned classification model (#2157: classify is model-only)."""
    from tests.canned_model import CannedProvider, install_canned_provider

    return install_canned_provider(monkeypatch, CannedProvider())


def _seed(vault: Path, count: int) -> list[Path]:
    """Write *count* unclassified fragments and return their paths, sorted."""
    paths = [
        write_fragment_file(
            vault=vault,
            fragment=Fragment(
                id=f"frag-batch-2202-{index:02d}",
                title=f"Batch fragment {index}",
                source=FragmentSource(platform=SourcePlatform.JOURNAL),
            ),
            body=f"synthetic batch body {index}",
        )
        for index in range(count)
    ]
    return sorted(paths)


class _PassHold:
    """Tracks whether the pass's own hold has the lock, by wrapping it.

    Probing the lock itself cannot tell the pass's hold from a writer's or
    from a concurrent probe's, so the tests ask the hold directly.
    """

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Wrap :class:`ContentMutationHold`'s take and let-go."""
        self.holds = 0
        real_take = ContentMutationHold.take
        real_let_go = ContentMutationHold.let_go

        def take(hold: ContentMutationHold) -> None:
            real_take(hold)
            self.holds += 1

        def let_go(hold: ContentMutationHold) -> None:
            if hold.held:
                self.holds -= 1
            real_let_go(hold)

        monkeypatch.setattr(ContentMutationHold, "take", take)
        monkeypatch.setattr(ContentMutationHold, "let_go", let_go)

    @property
    def held(self) -> bool:
        """Whether a pass holds the content lock right now."""
        return self.holds > 0


def _await_waiter(vault: Path) -> None:
    """Block until some thread is registered as waiting for *vault*'s lock."""
    holder = _fslock._thread_lock_holder_for(content_mutation_lock_path(vault))
    with holder.waiters_changed:
        assert holder.waiters_changed.wait_for(
            lambda: holder.waiters > 0, timeout=_WAIT_SECONDS
        )


class _Writer:
    """A foreground writer started while the pass holds the content lock.

    It takes the lock the way a journal save or an upload does, records that
    it got in, and lets go at once.
    """

    def __init__(self, vault: Path, events: list[str]) -> None:
        """Remember where to write and where to record."""
        self._vault = vault
        self._events = events
        self._thread: threading.Thread | None = None
        self.errors: list[BaseException] = []

    def start_and_await_waiting(self) -> None:
        """Start the writer and return once it is waiting for the lock."""
        self._thread = threading.Thread(target=self._run)
        self._thread.start()
        _await_waiter(self._vault)

    def _run(self) -> None:
        """Take the lock, record the admission, release."""
        try:
            with hold_content_mutation(self._vault):
                self._events.append("writer")
        except BaseException as exc:  # captured and asserted by the test
            self.errors.append(exc)

    def join(self) -> None:
        """Wait for the writer to finish."""
        assert self._thread is not None
        self._thread.join(timeout=_WAIT_SECONDS)
        assert not self._thread.is_alive()


def _once(action: Callable[[], None]) -> Callable[[], None]:
    """Return a callable that runs *action* on its first call only."""
    fired: list[bool] = []

    def run() -> None:
        if not fired:
            fired.append(True)
            action()

    return run


# --------------------------------------------------------------------------- #
# The lock primitive
# --------------------------------------------------------------------------- #


def test_a_deferring_acquirer_lets_a_registered_waiter_in_first(
    tmp_path: Path,
) -> None:
    """A pass re-taking the lock yields to a writer already waiting for it.

    ``threading.Lock`` is not FIFO, so without the deferral the thread that
    just released could take the lock straight back ahead of the waiter.
    """
    lock_path = tmp_path / "content.lock"
    events: list[str] = []
    holder = _fslock._thread_lock_holder_for(lock_path)

    def _writer() -> None:
        with _fslock.vault_lock(lock_path, timeout=_WAIT_SECONDS):
            events.append("writer")

    with _fslock.vault_lock(lock_path, timeout=_WAIT_SECONDS):
        writer = threading.Thread(target=_writer)
        writer.start()
        with holder.waiters_changed:
            assert holder.waiters_changed.wait_for(
                lambda: holder.waiters == 1, timeout=_WAIT_SECONDS
            )
    with _fslock.vault_lock(lock_path, timeout=_WAIT_SECONDS, defer_to_waiters=True):
        events.append("pass")
    writer.join(timeout=_WAIT_SECONDS)

    assert events == ["writer", "pass"]
    assert holder.waiters == 0


def test_a_deferring_acquirer_does_not_count_as_a_waiter(tmp_path: Path) -> None:
    """Two passes deferring to each other would wait forever; neither counts."""
    lock_path = tmp_path / "content.lock"
    holder = _fslock._thread_lock_holder_for(lock_path)

    with _fslock.vault_lock(lock_path, defer_to_waiters=True):
        assert holder.waiters == 0


# --------------------------------------------------------------------------- #
# Classify
# --------------------------------------------------------------------------- #


def _run_llm_classify(vault: Path) -> None:
    """Run a whole-vault ``llm`` pass over *vault*."""
    run_classify(vault_path=vault, config=CreekConfig(), method="llm", force=False)


def test_classify_calls_the_model_without_the_content_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The model round trip is the long part; nobody waits for it."""
    vault = tmp_path / "vault"
    _seed(vault, 3)
    held: list[bool] = []
    pass_hold = _PassHold(monkeypatch)
    real = classify_module._classify_one

    def _probed(**kwargs: Any) -> object:
        held.append(pass_hold.held)
        return real(**kwargs)

    monkeypatch.setattr(classify_module, "_classify_one", _probed)

    _run_llm_classify(vault)

    assert held == [False, False, False]


def test_a_writer_waiting_mid_pass_is_served_before_the_next_batch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A save that arrives while batch 1 writes lands before batch 2 loads."""
    vault = tmp_path / "vault"
    _seed(vault, 3)
    monkeypatch.setattr(classify_module, "CLASSIFY_BATCH_SIZE", 1)
    events: list[str] = []
    writer = _Writer(vault, events)
    start_writer = _once(writer.start_and_await_waiting)
    real_prepare = classify_module._prepare_fragment
    real_finalise = classify_module._finalise_fragment_write

    def _prepare(**kwargs: Any) -> object:
        events.append("load")
        return real_prepare(**kwargs)

    def _finalise(**kwargs: Any) -> None:
        events.append("write")
        real_finalise(**kwargs)
        start_writer()

    monkeypatch.setattr(classify_module, "_prepare_fragment", _prepare)
    monkeypatch.setattr(classify_module, "_finalise_fragment_write", _finalise)

    _run_llm_classify(vault)
    writer.join()

    assert writer.errors == []
    assert events == ["load", "write", "writer", "load", "write", "load", "write"]


@pytest.mark.parametrize(("seconds", "saved"), [(0.0, [0, 1, 2]), (60.0, [0, 0, 0])])
def test_a_slow_pass_saves_before_its_batch_is_done(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, seconds: float, saved: list[int]
) -> None:
    """A killed run used to lose every answer of its batch (#2543)."""
    vault = tmp_path / "vault"
    paths = _seed(vault, 3)
    monkeypatch.setattr(classify_module, "SAVE_EVERY_SECONDS", seconds)
    on_disk: list[int] = []
    real = classify_module._classify_one

    def _count_then_classify(**kwargs: Any) -> object:
        sorted_notes = [
            path
            for path in paths
            if "classification_method" in frontmatter.load(str(path)).metadata
        ]
        on_disk.append(len(sorted_notes))
        return real(**kwargs)

    monkeypatch.setattr(classify_module, "_classify_one", _count_then_classify)

    _run_llm_classify(vault)

    assert on_disk == saved
    for path in paths:
        assert frontmatter.load(str(path))["classification_method"] == "llm"


def test_a_fragment_edited_while_its_batch_was_out_is_not_overwritten(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A verdict computed from the old text is dropped, never written."""
    vault = tmp_path / "vault"
    (path,) = _seed(vault, 1)
    real = classify_module._classify_one

    def _edit_then_classify(**kwargs: Any) -> object:
        post = frontmatter.load(str(path))
        post.content = "the owner rewrote this while the model was thinking"
        path.write_text(frontmatter.dumps(post), encoding="utf-8")
        return real(**kwargs)

    monkeypatch.setattr(classify_module, "_classify_one", _edit_then_classify)

    _run_llm_classify(vault)

    after = frontmatter.load(str(path))
    assert after.content == "the owner rewrote this while the model was thinking"
    assert "classification_method" not in after.metadata


def test_a_fragment_removed_while_its_batch_was_out_is_not_recreated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A withdrawal that lands during the model call stays a withdrawal."""
    vault = tmp_path / "vault"
    first, second = _seed(vault, 2)
    monkeypatch.setattr(classify_module, "CLASSIFY_BATCH_SIZE", 1)
    bodies: list[str] = []
    real = classify_module._classify_one

    def _withdraw_then_classify(**kwargs: Any) -> object:
        bodies.append(str(kwargs["body"]))
        if len(bodies) == 1:
            with hold_content_mutation(vault):
                first.unlink()
                second.unlink()
        return real(**kwargs)

    monkeypatch.setattr(classify_module, "_classify_one", _withdraw_then_classify)

    _run_llm_classify(vault)

    assert not first.exists()
    assert not second.exists()
    assert len(bodies) == 1


# --------------------------------------------------------------------------- #
# Link
# --------------------------------------------------------------------------- #


def _fake_vectors(
    _self: EmbeddingLinker,
    fragments: list[Fragment],
    existing_ids: set[str] | None = None,
) -> dict[str, list[float]]:
    """Answer every fragment not already cached with a fixed small vector."""
    skip = existing_ids or set()
    return {f.id: [1.0, 0.0, 0.0] for f in fragments if f.id not in skip}


def test_the_embed_batches_run_without_the_lock_and_let_a_writer_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each embed batch runs unlocked; a waiter gets in before the next checkpoint."""
    vault = tmp_path / "vault"
    _seed(vault, 3)
    monkeypatch.setattr(link_module, "EMBEDDING_CHECKPOINT_BATCH", 1)
    events: list[str] = []
    held: list[bool] = []
    pass_hold = _PassHold(monkeypatch)
    writer = _Writer(vault, events)
    start_writer = _once(writer.start_and_await_waiting)

    def _embed(
        self: EmbeddingLinker,
        fragments: list[Fragment],
        existing_ids: set[str] | None = None,
        texts: Mapping[str, str] | None = None,
    ) -> dict[str, list[float]]:
        del texts  # the text is not what this test measures
        held.append(pass_hold.held)
        events.append("embed")
        return _fake_vectors(self, fragments, existing_ids)

    # Each batch's checkpoint is the write that takes the lock back (#2193
    # made it append-only; the one fold at the end is ``_persist_cache``).
    real_checkpoint = link_module._checkpoint

    def _checkpoint(*args: Any) -> None:
        events.append("checkpoint")
        real_checkpoint(*args)
        start_writer()

    monkeypatch.setattr(EmbeddingLinker, "generate_embeddings", _embed)
    monkeypatch.setattr(link_module, "_checkpoint", _checkpoint)

    run_link(vault_path=vault, config=CreekConfig(), method="embeddings", rebuild=False)
    writer.join()

    assert writer.errors == []
    assert held == [False, False, False]
    # The next embed batch runs unlocked, so it may overlap the writer; the
    # next checkpoint is the next time the pass takes the lock, and the
    # waiting writer must have been let in before it.
    checkpoints = [i for i, event in enumerate(events) if event == "checkpoint"]
    assert events[:2] == ["embed", "checkpoint"]
    assert checkpoints[0] < events.index("writer") < checkpoints[1]


def test_the_member_rewrites_let_a_writer_in_between_batches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Stamping a big cluster's members does not hold the vault shut."""
    vault = tmp_path / "vault"
    _embedded_eddy_fragments(vault)
    monkeypatch.setattr(link_module, "LINK_REWRITE_BATCH_SIZE", 1)
    events: list[str] = []
    writer = _Writer(vault, events)
    start_writer = _once(writer.start_and_await_waiting)
    real_rewrite = link_module.atomic_rewrite_text

    def _rewrite(path: Path, content: str) -> None:
        events.append("rewrite")
        real_rewrite(path, content)
        start_writer()

    monkeypatch.setattr(link_module, "atomic_rewrite_text", _rewrite)

    summary = run_link(
        vault_path=vault, config=CreekConfig(), method="eddies", rebuild=False
    )
    writer.join()

    assert writer.errors == []
    assert summary.member_fragments_updated == 6
    assert events[:3] == ["rewrite", "writer", "rewrite"]


@pytest.mark.parametrize("edited", [True, False], ids=["edited", "untouched"])
def test_a_member_edited_while_its_cluster_is_named_sinks_the_page(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, edited: bool
) -> None:
    """A page is never named after a body that has since changed (#2278).

    Before, only a *missing* member dropped its cluster, so the page kept a
    name derived from the old text while the member's own link was skipped.
    A later pass that finds its members settled writes the page.
    """
    vault = tmp_path / "vault"
    fragments = _embedded_eddy_fragments(vault)
    member = vault / "01-Fragments" / "Notes" / f"{fragments[0].id}.md"
    loaded = member.read_text(encoding="utf-8")
    pass_hold = _PassHold(monkeypatch)
    held: list[bool] = []
    real_name = link_module.name_clusters

    def _name_then_edit(*args: Any, **kwargs: Any) -> object:
        held.append(pass_hold.held)
        outcome = real_name(*args, **kwargs)
        if edited:
            with hold_content_mutation(vault):
                member.write_text(f"{loaded}\nan edit made meanwhile\n", "utf-8")
        return outcome

    def _link() -> link_module.LinkSummary:
        return run_link(
            vault_path=vault, config=CreekConfig(), method="eddies", rebuild=False
        )

    with monkeypatch.context() as patch:
        patch.setattr(link_module, "name_clusters", _name_then_edit)
        summary = _link()

    assert held == [False]
    assert summary.eddies_detected == 1
    assert summary.eddies_written == (0 if edited else 1)
    assert summary.member_fragments_updated == (0 if edited else 6)
    assert any((vault / "03-Eddies").rglob("*.md")) is not edited

    if edited:
        member.write_text(loaded, "utf-8")
        assert _link().eddies_written == 1


def test_clustering_runs_unlocked_and_a_withdrawn_member_sinks_its_cluster(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cluster that lost a member mid-pass writes no page and stamps nobody.

    The page's name and membership were derived from the withdrawn fragment,
    so writing it would put a trace of withdrawn content back in the vault.
    """
    vault = tmp_path / "vault"
    fragments = _embedded_eddy_fragments(vault)
    notes = vault / "01-Fragments" / "Notes"
    held: list[bool] = []
    pass_hold = _PassHold(monkeypatch)
    real_detect = link_module.EddyDetector.detect_eddies

    def _detect_then_withdraw(
        self: link_module.EddyDetector, *args: Any, **kwargs: Any
    ) -> object:
        held.append(pass_hold.held)
        eddies = real_detect(self, *args, **kwargs)
        with hold_content_mutation(vault):
            (notes / f"{fragments[0].id}.md").unlink()
        return eddies

    monkeypatch.setattr(
        link_module.EddyDetector, "detect_eddies", _detect_then_withdraw
    )

    summary = run_link(
        vault_path=vault, config=CreekConfig(), method="eddies", rebuild=False
    )

    assert held == [False]
    assert summary.eddies_detected == 1
    assert summary.eddies_written == 0
    assert summary.member_fragments_updated == 0
    assert not any((vault / "03-Eddies").rglob("*.md"))
    for path in notes.glob("*.md"):
        assert frontmatter.load(str(path)).metadata.get("eddies", []) == []
