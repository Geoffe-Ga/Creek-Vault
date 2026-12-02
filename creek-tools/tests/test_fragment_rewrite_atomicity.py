"""A pass killed mid-rewrite never empties a fragment (#2191).

Classify stamps each fragment it classifies, and the eddies/threads link
stages rewrite every member of a changed cluster. All three rewrote the
file with ``Path.write_text``, which truncates the real path before the
new bytes land, so a SIGKILL or OOM kill in that window left a zero-byte
or half-written note under its real name. ``try_load_fragment`` then
rejects it as "not a Creek fragment" and the owner's writing drops out of
every later pass without an error.

These tests interrupt each rewrite at the two places a kill can land —
part-way through the bytes, and after the bytes but before the commit —
and require the note on disk to be byte-identical to what was there,
with no stray stage file beside it. The interruption is a
:class:`BaseException` so that no ``except OSError`` on the way out can
mistake it for a recoverable write failure, just as nothing gets to
handle a real SIGKILL.

The success-path tests pin what the rewrite must keep from
``write_text``: the same bytes and the same file mode and owner.
"""

from __future__ import annotations

import os
import pathlib
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import frontmatter
import pytest

from creek.classify.classify_engine import _rewrite_frontmatter, _write_fragment
from creek.link.link_engine import (
    _load_fragments,
    _persist_fragment_link_updates,
    _StageLock,
)
from creek.models import (
    Fragment,
    FragmentSource,
    Frequency,
    FrequencyClassification,
    Phase,
    SourcePlatform,
    WavelengthClassification,
)
from creek.vault.mutations import hold_content_mutation_in_batches
from creek.vault.reader import try_load_fragment

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

_BODY = "The owner's own words, which no pass may lose.\n" * 8
_FRAGMENT_ID = "n0042"


class _SimulatedKill(BaseException):
    """Stands in for a SIGKILL: nothing on the way out may handle it."""


def _fragment() -> Fragment:
    """Build the fragment every scenario rewrites."""
    created = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
    return Fragment(
        id=_FRAGMENT_ID,
        title="A note worth keeping",
        source=FragmentSource(platform=SourcePlatform.CLAUDE),
        created=created,
        ingested=created,
        frequency=FrequencyClassification(primary=Frequency.UNCLASSIFIED),
        wavelength=WavelengthClassification(phase=Phase.UNCLASSIFIED),
    )


def _seed(vault: Path) -> Path:
    """Write the fragment under ``01-Fragments/Notes`` and return its path."""
    notes = vault / "01-Fragments" / "Notes"
    notes.mkdir(parents=True)
    post = frontmatter.Post(content=_BODY, **_fragment().model_dump(mode="json"))
    target = notes / f"{_FRAGMENT_ID}.md"
    target.write_text(frontmatter.dumps(post), encoding="utf-8")
    target.chmod(0o644)
    return target


def _raw(md_file: Path) -> dict[str, object]:
    """Return *md_file*'s frontmatter as a plain dict."""
    return dict(frontmatter.load(str(md_file)).metadata)


def _rewrite_via_classify(md_file: Path) -> None:
    """Stamp *md_file* the way a classify pass does."""
    _write_fragment(
        md_file=md_file,
        fragment=_fragment(),
        body=_BODY,
        method="manual",
        raw=_raw(md_file),
        reasoning="",
    )


def _rewrite_via_narrow_writer(md_file: Path) -> None:
    """Rewrite *md_file* through the tier/tags-only writers' shared tail."""
    metadata = _raw(md_file)
    metadata["tags"] = ["kept"]
    _rewrite_frontmatter(md_file=md_file, body=_BODY, metadata=metadata)


def _rewrite_via_link(md_file: Path) -> None:
    """Assign an eddy the way the eddies link stage does."""
    before = _fragment()
    after = before.model_copy(update={"eddies": ["eddy-one"]})
    vault = md_file.parents[2]
    with hold_content_mutation_in_batches(vault) as hold:
        _fragments, seen = _load_fragments(vault)
        written = _persist_fragment_link_updates(
            original=[before],
            updated=[after],
            stage=_StageLock(hold=hold, seen=seen),
            changed=lambda old, new: old.eddies != new.eddies,
        )
    assert written == 1


_REWRITERS: dict[str, Callable[[Path], None]] = {
    "classify": _rewrite_via_classify,
    "narrow_writer": _rewrite_via_narrow_writer,
    "link": _rewrite_via_link,
}


def _kill_mid_write(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make every file write die after half its bytes are on disk.

    Covers both writers a rewrite might use: ``Path.write_text`` (which
    truncates the real path first) and a raw ``os.write`` on a stage
    descriptor.
    """
    real_write = os.write

    def _write_text(self: Path, data: str, *_args: object, **_kwargs: object) -> int:
        """Truncate *self*, write half of *data*, then die.

        Raises:
            _SimulatedKill: Always, after the partial write.
        """
        with self.open("w", encoding="utf-8") as handle:
            handle.write(data[: len(data) // 2])
        raise _SimulatedKill

    def _os_write(fd: int, data: bytes) -> int:
        """Write half of *data* to *fd*, then die.

        Raises:
            _SimulatedKill: Always, after the partial write.
        """
        real_write(fd, bytes(data)[: len(data) // 2])
        raise _SimulatedKill

    monkeypatch.setattr(pathlib.Path, "write_text", _write_text)
    monkeypatch.setattr(os, "write", _os_write)


def _kill_before_commit(monkeypatch: pytest.MonkeyPatch) -> None:
    """Let the bytes be written in full, then die before they are committed.

    For ``Path.write_text`` the commit and the write are the same act, so
    the kill lands after it truncated the target and before its bytes.
    """

    def _write_text(self: Path, *_args: object, **_kwargs: object) -> int:
        """Truncate *self*, then die.

        Raises:
            _SimulatedKill: Always, after the truncation.
        """
        self.open("w", encoding="utf-8").close()
        raise _SimulatedKill

    def _replace(*_args: object, **_kwargs: object) -> None:
        """Die where the rename would have committed the new bytes.

        Raises:
            _SimulatedKill: Always.
        """
        raise _SimulatedKill

    monkeypatch.setattr(pathlib.Path, "write_text", _write_text)
    monkeypatch.setattr(os, "replace", _replace)


_KILLS: dict[str, Callable[[pytest.MonkeyPatch], None]] = {
    "mid_write": _kill_mid_write,
    "before_commit": _kill_before_commit,
}


@pytest.mark.parametrize("kill", sorted(_KILLS))
@pytest.mark.parametrize("rewriter", sorted(_REWRITERS))
def test_a_killed_rewrite_leaves_the_fragment_intact(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    rewriter: str,
    kill: str,
) -> None:
    """The note survives byte-for-byte, readable, with nothing beside it."""
    md_file = _seed(tmp_path)
    original = md_file.read_bytes()
    raw = _raw(md_file)

    with monkeypatch.context() as patch:
        _KILLS[kill](patch)
        with pytest.raises(_SimulatedKill):
            _REWRITERS[rewriter](md_file)

    assert md_file.read_bytes() == original
    assert sorted(p.name for p in md_file.parent.iterdir()) == [md_file.name]
    loaded = try_load_fragment(md_file)
    assert loaded is not None
    assert loaded[0].id == raw["id"]


@pytest.mark.parametrize("mode", [0o644, 0o640])
@pytest.mark.parametrize("rewriter", sorted(_REWRITERS))
def test_a_rewrite_keeps_the_fragment_mode_and_owner(
    tmp_path: Path, rewriter: str, mode: int
) -> None:
    """A rewritten note keeps the mode and owner it had, as before #2191."""
    md_file = _seed(tmp_path)
    md_file.chmod(mode)
    before = md_file.stat()

    _REWRITERS[rewriter](md_file)

    after = md_file.stat()
    assert after.st_mode & 0o777 == mode
    assert (after.st_uid, after.st_gid) == (before.st_uid, before.st_gid)
    assert sorted(p.name for p in md_file.parent.iterdir()) == [md_file.name]


def test_a_rewrite_writes_the_same_bytes_write_text_did(tmp_path: Path) -> None:
    """The committed note is exactly ``frontmatter.dumps`` of the new post."""
    md_file = _seed(tmp_path)
    metadata = _raw(md_file)
    metadata["tags"] = ["kept"]
    expected = frontmatter.Post(content=_BODY)
    expected.metadata.update(metadata)

    _rewrite_frontmatter(md_file=md_file, body=_BODY, metadata=metadata)

    assert md_file.read_text(encoding="utf-8") == frontmatter.dumps(expected)
