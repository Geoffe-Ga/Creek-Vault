"""Tests for :mod:`creek._fsio` — the short-write-safe I/O primitives (#987).

``os.write`` is allowed to write fewer bytes than it was handed. Every
raw ``os.write`` call site in the vault/save writers ignored the returned
count, so a short write silently truncated the file at its *final* path
(there is no tempfile + ``os.replace`` in those paths). These tests pin
the primitives that close that hole:

* :func:`creek._fsio.write_all` — loops until the whole buffer is drained,
  and raises rather than spinning when the descriptor stops making
  forward progress.
* :func:`creek._fsio.create_exclusive` — ``O_CREAT | O_EXCL`` create plus
  a fully-drained write, unlinking the partial file if anything goes
  wrong so a truncated body is never promoted to the real path.
* :func:`creek._fsio.atomic_write_text` — tempfile + ``os.replace``
  staging for whole-file *rewrites* (#1312). Unlike the two above it
  writes to a scratch path and promotes it, so a reader of the real path
  sees either the old content or the new one and never a half-written
  mixture. This is the write half of the consent log's durability
  contract: a torn rewrite is what manufactured the corrupt log that
  ``creek.consent`` now has to quarantine.
* :func:`creek._fsio.atomic_replace_path` — the same commit protocol for
  a writer that is handed a *path* instead of bytes (#1441). It yields a
  sibling scratch path, ``fsync``s it and renames it into place, which is
  what stops a torn ``embeddings.parquet`` write from destroying the
  cache it was replacing.

No ``InterruptedError`` test lives here on purpose: per PEP 475 a signal
that arrives after ``n > 0`` bytes is reported as a short *success*, so
``os.write`` cannot surface ``InterruptedError`` for a partial write.
"""

from __future__ import annotations

import errno
import os
from typing import TYPE_CHECKING

import pytest

from creek._fsio import (
    atomic_replace_path,
    atomic_rewrite_bytes,
    atomic_rewrite_text,
    atomic_write_text,
    create_exclusive,
    write_all,
)

if TYPE_CHECKING:
    from pathlib import Path

    from conftest import ShortWriteController

# A distinctive tail makes a halved write unmistakable: a truncated file
# keeps the leading ``x`` run but loses ``TAIL``.
_PAYLOAD = b"x" * 400 + b"TAIL"


def _open_new(path: Path) -> int:
    """Create *path* exclusively and return the writable descriptor."""
    return os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)


def test_write_all_drains_short_writes(
    tmp_path: Path,
    short_write: ShortWriteController,
) -> None:
    """Every byte lands on disk even when each ``os.write`` writes half."""
    short_write.halve()
    path = tmp_path / "halved.bin"

    fd = _open_new(path)
    try:
        write_all(fd, _PAYLOAD)
    finally:
        os.close(fd)

    assert path.read_bytes() == _PAYLOAD
    assert short_write.calls > 1


def test_write_all_drains_one_byte_at_a_time(
    tmp_path: Path,
    short_write: ShortWriteController,
) -> None:
    """A one-byte-per-call descriptor still yields the exact payload.

    Pins the offset arithmetic: exactly ``len(payload)`` calls are needed,
    so an off-by-one advance or a wrong loop condition changes the count.
    """
    short_write.one_byte()
    path = tmp_path / "dribble.bin"

    fd = _open_new(path)
    try:
        write_all(fd, _PAYLOAD)
    finally:
        os.close(fd)

    assert path.read_bytes() == _PAYLOAD
    assert short_write.calls == len(_PAYLOAD)


def test_write_all_raises_when_no_progress(
    tmp_path: Path,
    short_write: ShortWriteController,
) -> None:
    """A descriptor that writes nothing raises ``EIO`` instead of spinning."""
    short_write.stall()
    path = tmp_path / "stalled.bin"

    fd = _open_new(path)
    try:
        with pytest.raises(OSError) as excinfo:
            write_all(fd, _PAYLOAD)
    finally:
        os.close(fd)

    assert excinfo.value.errno == errno.EIO
    assert path.read_bytes() == b""


def test_write_all_accepts_empty_payload(
    tmp_path: Path,
    short_write: ShortWriteController,
) -> None:
    """An empty payload is a no-op: the loop is never entered.

    ``stall`` is installed so a spurious ``os.write(fd, b"")`` would be
    seen as zero forward progress and raise — the test would then fail
    loudly rather than quietly tolerate the wasted syscall.
    """
    short_write.stall()
    path = tmp_path / "empty.bin"

    fd = _open_new(path)
    try:
        write_all(fd, b"")
    finally:
        os.close(fd)

    assert short_write.calls == 0
    assert path.read_bytes() == b""


def test_create_exclusive_writes_all_bytes_under_short_writes(
    tmp_path: Path,
    short_write: ShortWriteController,
) -> None:
    """``create_exclusive`` drains the whole payload despite short writes."""
    short_write.halve()
    path = tmp_path / "created.md"

    create_exclusive(path, _PAYLOAD)

    assert path.read_bytes() == _PAYLOAD
    assert short_write.calls > 1


def test_create_exclusive_propagates_file_exists_when_path_taken(
    tmp_path: Path,
) -> None:
    """``FileExistsError`` propagates untouched and the old file survives.

    Both writers' collision-retry loops key on ``FileExistsError``, so
    swallowing or re-wrapping it would turn a counter-suffix retry into a
    hard failure. The existing bytes must also be left alone — the
    unlink-on-failure cleanup must not fire on a create that never
    happened.
    """
    path = tmp_path / "taken.md"
    path.write_bytes(b"original contents")

    with pytest.raises(FileExistsError):
        create_exclusive(path, _PAYLOAD)

    assert path.read_bytes() == b"original contents"


def test_create_exclusive_unlinks_partial_file_when_write_raises_midway(
    tmp_path: Path,
    short_write: ShortWriteController,
) -> None:
    """A mid-write ``ENOSPC`` leaves no half-written file at the real path."""
    short_write.fail_after_half(errno.ENOSPC)
    path = tmp_path / "nospace.md"

    with pytest.raises(OSError) as excinfo:
        create_exclusive(path, _PAYLOAD)

    assert excinfo.value.errno == errno.ENOSPC
    assert not path.exists()


def test_create_exclusive_unlinks_when_write_makes_no_progress(
    tmp_path: Path,
    short_write: ShortWriteController,
) -> None:
    """A stalled descriptor raises ``EIO`` and leaves no empty file behind."""
    short_write.stall()
    path = tmp_path / "stalled.md"

    with pytest.raises(OSError) as excinfo:
        create_exclusive(path, _PAYLOAD)

    assert excinfo.value.errno == errno.EIO
    assert not path.exists()


# ---------------------------------------------------------------------------
# atomic_write_text (#1312)
# ---------------------------------------------------------------------------


def _tmp_residue(directory: Path) -> list[str]:
    """Return the names of any leftover ``.tmp`` files in *directory*.

    Args:
        directory: Directory the atomic write targeted.

    Returns:
        Sorted names of every entry whose name ends in ``.tmp``.
    """
    return sorted(p.name for p in directory.iterdir() if p.name.endswith(".tmp"))


def test_atomic_write_text_round_trips_content(tmp_path: Path) -> None:
    """The exact text handed in is the exact text read back."""
    target = tmp_path / "log.json"
    content = '{"records": []}\n'

    atomic_write_text(target, content)

    assert target.read_text(encoding="utf-8") == content


def test_atomic_write_text_replaces_existing_content(tmp_path: Path) -> None:
    """Writing over an existing file replaces it wholesale, with no remnant.

    The stale content is deliberately *longer* than the replacement: a
    naive in-place write would leave the tail of the old bytes behind,
    which is exactly the torn-file shape ``creek.consent`` quarantines.
    """
    target = tmp_path / "log.json"
    target.write_text("stale much longer previous content\n", encoding="utf-8")

    atomic_write_text(target, "fresh\n")

    assert target.read_text(encoding="utf-8") == "fresh\n"


def test_atomic_write_text_leaves_no_tmp_residue(tmp_path: Path) -> None:
    """A successful write leaves only the target file in the directory."""
    target = tmp_path / "log.json"

    atomic_write_text(target, "content\n")

    assert _tmp_residue(tmp_path) == []
    assert [p.name for p in tmp_path.iterdir()] == ["log.json"]


def test_atomic_write_text_creates_an_owner_only_file(tmp_path: Path) -> None:
    """The staged file lands at 0o600, not this module's 0o644 default.

    ``mkstemp`` creates owner-only, and ``os.replace`` does not restore
    the target's previous mode. That divergence from
    ``_NEW_FILE_MODE`` is deliberate — the first consumer is the consent
    log, an operator-private audit record naming source paths and
    operator identity — so it is pinned rather than left incidental.
    """
    target = tmp_path / "log.json"

    atomic_write_text(target, "content\n")

    assert target.stat().st_mode & 0o777 == 0o600


def test_atomic_write_text_preserves_original_when_replace_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed rename leaves the previous content intact and no debris.

    This is the property the consent log depends on: an interrupted
    save must not be able to truncate the record of prior grants.
    """
    target = tmp_path / "log.json"
    original = "original content\n"
    target.write_text(original, encoding="utf-8")

    def _refuse(*_args: object, **_kwargs: object) -> None:
        """Stand in for ``os.replace`` on a filesystem that refuses it.

        Raises:
            OSError: Always, to simulate a refused rename.
        """
        raise OSError("rename refused")

    monkeypatch.setattr("creek._fsio.os.replace", _refuse)

    with pytest.raises(OSError, match="rename refused"):
        atomic_write_text(target, "replacement\n")

    assert target.read_text(encoding="utf-8") == original
    assert _tmp_residue(tmp_path) == []


# ---------------------------------------------------------------------------
# atomic_rewrite_text (#2191)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("mode", [0o644, 0o640, 0o600])
def test_atomic_rewrite_text_keeps_the_existing_file_mode(
    tmp_path: Path, mode: int
) -> None:
    """An in-place rewrite keeps the target's mode, as ``write_text`` did.

    ``atomic_write_text`` narrows every file it touches to 0o600 (#1405).
    A vault note rewritten by a pass must not change permission just
    because the pass rewrote it, so the rewrite helper copies the old
    mode onto the stage file before committing it.
    """
    target = tmp_path / "n0042.md"
    target.write_text("old\n", encoding="utf-8")
    target.chmod(mode)

    atomic_rewrite_text(target, "new\n")

    assert target.read_text(encoding="utf-8") == "new\n"
    assert target.stat().st_mode & 0o777 == mode
    assert _tmp_residue(tmp_path) == []


def test_atomic_rewrite_text_keeps_the_existing_owner(tmp_path: Path) -> None:
    """The rewritten file keeps the uid and gid the original carried."""
    target = tmp_path / "n0042.md"
    target.write_text("old\n", encoding="utf-8")
    before = target.stat()

    atomic_rewrite_text(target, "new\n")

    after = target.stat()
    assert (after.st_uid, after.st_gid) == (before.st_uid, before.st_gid)


def test_atomic_rewrite_text_hands_a_foreign_owned_note_back_to_its_owner(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A note owned by someone else is ``chown``ed back after the stage.

    The stage file is created by this process, so without the ``chown``
    a group-writable note owned by another account would change hands
    on its first rewrite. The target's owner is faked so the test does
    not need root.
    """
    target = tmp_path / "n0042.md"
    target.write_text("old\n", encoding="utf-8")
    real = target.stat()
    foreign = (real.st_uid + 1, real.st_gid + 1)
    calls: list[tuple[int, int]] = []
    monkeypatch.setattr(
        "creek._fsio._existing_identity",
        lambda _path: (0o644, *foreign),
    )
    monkeypatch.setattr(
        "creek._fsio.os.fchown",
        lambda _fd, uid, gid: calls.append((uid, gid)),
    )

    atomic_rewrite_text(target, "new\n")

    assert calls == [foreign]
    assert target.read_text(encoding="utf-8") == "new\n"


def test_atomic_rewrite_text_still_rewrites_when_chown_is_refused(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unprivileged process that may not ``chown`` still commits the note.

    Refusing the rewrite over ownership would drop the classification;
    ``write_text`` could rewrite such a note, so this must too.
    """
    target = tmp_path / "n0042.md"
    target.write_text("old\n", encoding="utf-8")
    real = target.stat()
    monkeypatch.setattr(
        "creek._fsio._existing_identity",
        lambda _path: (0o644, real.st_uid + 1, real.st_gid),
    )

    def _refuse(*_args: object) -> None:
        """Refuse the ``chown`` as the kernel does for a non-owner.

        Raises:
            PermissionError: Always.
        """
        raise PermissionError(errno.EPERM, "not permitted")

    monkeypatch.setattr("creek._fsio.os.fchown", _refuse)

    atomic_rewrite_text(target, "new\n")

    assert target.read_text(encoding="utf-8") == "new\n"
    assert _tmp_residue(tmp_path) == []


def test_atomic_rewrite_text_creates_a_missing_target_at_note_mode(
    tmp_path: Path,
) -> None:
    """A target that vanished is written at the vault's 0o644 note mode."""
    target = tmp_path / "n0042.md"

    atomic_rewrite_text(target, "new\n")

    assert target.read_text(encoding="utf-8") == "new\n"
    assert target.stat().st_mode & 0o777 == 0o644


def test_atomic_rewrite_text_preserves_original_when_the_write_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A write that dies part-way leaves the original byte-intact.

    The stage handle accepts half the payload and then raises, the shape
    of a process losing its disk or being killed mid-flush.
    """
    target = tmp_path / "n0042.md"
    original = "original content that must survive\n"
    target.write_text(original, encoding="utf-8")
    real_write = os.write

    def _half_then_fail(fd: int, data: bytes) -> int:
        """Write half of *data*, then refuse.

        Raises:
            OSError: Always, after the partial write.
        """
        real_write(fd, bytes(data)[: len(data) // 2])
        raise OSError(errno.ENOSPC, "disk full")

    monkeypatch.setattr("creek._fsio.os.write", _half_then_fail)

    with pytest.raises(OSError, match="disk full"):
        atomic_rewrite_text(target, "replacement " * 50)

    assert target.read_text(encoding="utf-8") == original
    assert _tmp_residue(tmp_path) == []


def test_atomic_rewrite_text_writes_through_a_symlink(tmp_path: Path) -> None:
    """An alias stays an alias and the note it names is what changes (#2276).

    ``write_text`` followed the link. Renaming over it would leave the real
    note stale and turn the alias into a second copy.
    """
    real_dir = tmp_path / "real"
    real_dir.mkdir()
    real = real_dir / "note.md"
    real.write_text("old\n", encoding="utf-8")
    alias = tmp_path / "alias.md"
    alias.symlink_to(real)

    atomic_rewrite_text(alias, "new\n")

    assert alias.is_symlink()
    assert real.read_text(encoding="utf-8") == "new\n"
    assert _tmp_residue(tmp_path) == _tmp_residue(real_dir) == []


def test_atomic_rewrite_bytes_keeps_bytes_that_are_not_text(tmp_path: Path) -> None:
    """The bytes land exactly: no decoding, no newline translation (#2276)."""
    target = tmp_path / "note.md"
    target.write_bytes(b"old")
    data = b"\xff\xfe not utf-8\r\nno final newline"

    atomic_rewrite_bytes(target, data)

    assert target.read_bytes() == data


def test_atomic_rewrite_text_rewrites_a_note_with_the_longest_name(
    tmp_path: Path,
) -> None:
    """A title-derived name at the filesystem's limit still stages (#2276)."""
    target = tmp_path / f"{'n' * 252}.md"
    target.write_text("old\n", encoding="utf-8")

    atomic_rewrite_text(target, "new\n")

    assert target.read_text(encoding="utf-8") == "new\n"


# ---------------------------------------------------------------------------
# atomic_replace_path (#1441)
# ---------------------------------------------------------------------------


def test_atomic_replace_path_commits_the_filled_file(tmp_path: Path) -> None:
    """Whatever the caller writes to the yielded path lands at the target."""
    target = tmp_path / "cache.bin"
    target.write_bytes(b"previous")

    with atomic_replace_path(target) as staged:
        staged.write_bytes(_PAYLOAD)

    assert target.read_bytes() == _PAYLOAD
    assert _tmp_residue(tmp_path) == []


def test_atomic_replace_path_yields_a_sibling_of_the_target(tmp_path: Path) -> None:
    """The scratch path shares the target's directory.

    ``os.replace`` raises ``EXDEV`` across filesystems, so staging in
    the system temp directory would silently stop being atomic on any
    vault that lives on its own volume.
    """
    nested = tmp_path / "00-Creek-Meta"
    nested.mkdir()
    target = nested / "embeddings.parquet"

    with atomic_replace_path(target) as staged:
        assert staged.parent == target.parent
        assert staged != target
        staged.write_bytes(b"x")


def test_atomic_replace_path_preserves_target_when_the_writer_raises(
    tmp_path: Path,
) -> None:
    """A writer that fails part-way leaves the previous file byte-intact."""
    target = tmp_path / "cache.bin"
    original = b"the previous, still-good artifact"
    target.write_bytes(original)

    with (
        pytest.raises(RuntimeError, match="disk full"),
        atomic_replace_path(target) as staged,
    ):
        staged.write_bytes(b"half a repl")
        raise RuntimeError("disk full")

    assert target.read_bytes() == original
    assert _tmp_residue(tmp_path) == []


def test_atomic_replace_path_preserves_target_when_replace_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A refused rename leaves the previous file intact and no debris."""
    target = tmp_path / "cache.bin"
    original = b"the previous, still-good artifact"
    target.write_bytes(original)

    def _refuse(*_args: object, **_kwargs: object) -> None:
        """Stand in for ``os.replace`` on a filesystem that refuses it.

        Raises:
            OSError: Always, to simulate a refused rename.
        """
        raise OSError("rename refused")

    monkeypatch.setattr("creek._fsio.os.replace", _refuse)

    with (
        pytest.raises(OSError, match="rename refused"),
        atomic_replace_path(target) as staged,
    ):
        staged.write_bytes(b"replacement")

    assert target.read_bytes() == original
    assert _tmp_residue(tmp_path) == []


def test_atomic_replace_path_fsyncs_before_it_renames(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The staged bytes reach the platter before the name is committed.

    Renaming an unflushed file swaps a durable artifact for one whose
    contents a power loss can still drop, so the ordering — not merely
    the presence of an ``fsync`` — is what makes the replace safe.
    """
    target = tmp_path / "cache.bin"
    calls: list[str] = []
    real_fsync = os.fsync
    real_replace = os.replace

    def _record_fsync(fd: int) -> None:
        """Note the fsync, then perform it.

        Args:
            fd: Descriptor handed to ``os.fsync``.
        """
        calls.append("fsync")
        real_fsync(fd)

    def _record_replace(src: str, dst: str) -> None:
        """Note the rename, then perform it.

        Args:
            src: Staged path being committed.
            dst: Final path being replaced.
        """
        calls.append("replace")
        real_replace(src, dst)

    monkeypatch.setattr("creek._fsio.os.fsync", _record_fsync)
    monkeypatch.setattr("creek._fsio.os.replace", _record_replace)

    with atomic_replace_path(target) as staged:
        staged.write_bytes(_PAYLOAD)

    assert calls == ["fsync", "replace"]
    assert target.read_bytes() == _PAYLOAD
