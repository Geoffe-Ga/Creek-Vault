"""The two places a kill can land in a file rewrite (#2191, #2276).

Shared by the suites that pin "an interrupted rewrite leaves the note whole".
Each function patches the write primitives so that the process dies at one
point: part-way through the bytes, or after the bytes but before they are
committed. ``Path.write_text`` and ``Path.write_bytes`` are covered as well as
the staged writer, so a rewrite that goes back to them fails these tests.
"""

from __future__ import annotations

import os
import pathlib
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    import pytest


class SimulatedKill(BaseException):
    """Stands in for a SIGKILL: nothing on the way out may handle it."""


def _encoded(data: str | bytes) -> bytes:
    """Return *data* as the bytes that would reach the disk."""
    return data.encode("utf-8") if isinstance(data, str) else data


def kill_mid_write(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make every file write die after half its bytes are on disk.

    Args:
        monkeypatch: The patcher, scoped by the caller to the rewrite.
    """
    real_write = os.write

    def _truncating_write(
        self: Path, data: str | bytes, *_args: object, **_kwargs: object
    ) -> int:
        """Truncate *self*, write half of *data*, then die.

        Raises:
            SimulatedKill: Always, after the partial write.
        """
        payload = _encoded(data)
        with self.open("wb") as handle:
            handle.write(payload[: len(payload) // 2])
        raise SimulatedKill

    def _os_write(fd: int, data: bytes) -> int:
        """Write half of *data* to *fd*, then die.

        Raises:
            SimulatedKill: Always, after the partial write.
        """
        real_write(fd, bytes(data)[: len(data) // 2])
        raise SimulatedKill

    monkeypatch.setattr(pathlib.Path, "write_text", _truncating_write)
    monkeypatch.setattr(pathlib.Path, "write_bytes", _truncating_write)
    monkeypatch.setattr(os, "write", _os_write)


def kill_before_commit(monkeypatch: pytest.MonkeyPatch) -> None:
    """Let the bytes be written in full, then die before they are committed.

    For ``Path.write_text`` the commit and the write are the same act, so
    the kill lands after it truncated the target and before its bytes.

    Args:
        monkeypatch: The patcher, scoped by the caller to the rewrite.
    """

    def _truncate(self: Path, *_args: object, **_kwargs: object) -> int:
        """Truncate *self*, then die.

        Raises:
            SimulatedKill: Always, after the truncation.
        """
        self.open("wb").close()
        raise SimulatedKill

    def _replace(*_args: object, **_kwargs: object) -> None:
        """Die where the rename would have committed the new bytes.

        Raises:
            SimulatedKill: Always.
        """
        raise SimulatedKill

    monkeypatch.setattr(pathlib.Path, "write_text", _truncate)
    monkeypatch.setattr(pathlib.Path, "write_bytes", _truncate)
    monkeypatch.setattr(os, "replace", _replace)


KILLS: dict[str, Callable[[pytest.MonkeyPatch], None]] = {
    "mid_write": kill_mid_write,
    "before_commit": kill_before_commit,
}
"""Each kill point by name, for ``parametrize``."""
