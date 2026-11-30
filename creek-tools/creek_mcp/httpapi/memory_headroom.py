"""Shed a content write instead of admitting it into an out-of-memory kill.

A managed vault is a 1 GB Machine with no swap. On 2026-11-29 the kernel
OOM-killed the vault mid-pass while uploads kept arriving; every in-flight
write died with the process, and the restart re-admitted the same load
(incident RCA, R2 and R6). A base64 upload is the largest allocation a request
makes — the body, its decoded bytes and the ingest that follows — so when the
Machine is nearly out of memory, refusing it with the retryable ``503
temporarily_unavailable`` the route already publishes (it is what a busy vault
answers) is strictly better than accepting it: the caller retries after
``Retry-After``, and the process survives to serve the retry.

Headroom is the kernel's ``MemAvailable`` — free plus reclaimable memory, the
figure the RCA's Fly metrics charted — read from ``/proc/meminfo``. Where that
file does not exist (a developer's macOS) nothing is ever shed.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Final

MIN_AVAILABLE_MEMORY_ENV: Final[str] = "CREEK_MIN_AVAILABLE_MEMORY_MB"
"""Operator override for the shedding floor, in MiB; ``0`` disables shedding."""

DEFAULT_MIN_AVAILABLE_MEMORY_MB: Final[int] = 128
"""Shed below this much available memory: one decoded upload plus its ingest."""

_MEMINFO: Final[Path] = Path("/proc/meminfo")
_AVAILABLE_KEY: Final[str] = "MemAvailable:"
_KIB_PER_MIB: Final[int] = 1024


def available_memory_mb(meminfo: Path = _MEMINFO) -> int | None:
    """Return the kernel's ``MemAvailable`` in MiB, or ``None`` when unknown.

    Args:
        meminfo: The ``/proc/meminfo`` to read (a parameter for tests).

    Returns:
        Whole MiB, or ``None`` when the file is absent or has no such line.
    """
    try:
        text = meminfo.read_text(encoding="ascii")
    except (OSError, UnicodeDecodeError):
        return None
    for line in text.splitlines():
        if line.startswith(_AVAILABLE_KEY):
            fields = line.split()
            if len(fields) >= 2 and fields[1].isdigit():
                return int(fields[1]) // _KIB_PER_MIB
    return None


def _floor_mb() -> int:
    """Return the configured shedding floor in MiB.

    Returns:
        The override when it is a non-negative integer, else the default.
    """
    raw = os.environ.get(MIN_AVAILABLE_MEMORY_ENV, "").strip()
    if raw.isdigit():
        return int(raw)
    return DEFAULT_MIN_AVAILABLE_MEMORY_MB


def memory_headroom_low(meminfo: Path = _MEMINFO) -> bool:
    """Return whether a large content write should be shed right now.

    Args:
        meminfo: The ``/proc/meminfo`` to read (a parameter for tests).

    Returns:
        ``True`` only when available memory is known and below the floor.
    """
    floor = _floor_mb()
    if floor == 0:
        return False
    available = available_memory_mb(meminfo)
    return available is not None and available < floor
