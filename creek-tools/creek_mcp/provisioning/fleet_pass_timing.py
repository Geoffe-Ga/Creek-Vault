"""Bound a scheduled fleet pass by the fleet it walks, and survive an overrun (#2207).

A fleet pass inventories every vault serially: one app read, one Machines
read and one volumes read per vault, after one organization listing. At 100
vaults that is 301 Fly calls, so a fixed window either fits the small fleet
of today and fails the large one, or is too loose to notice a stall.

Before this, the hourly reconcile raised once it took longer than the
reviewed 120-second window; the scheduler ended, and the supervisor stopped
the edge and the worker with it, so a slow provider alone could take every
vault offline. Now:

* the window scales with the allocations a pass walks:
  :data:`FLEET_PASS_BASE_SECONDS` plus
  :data:`FLEET_PASS_SECONDS_PER_ALLOCATION` per active allocation, with the
  reconcile's configured interruption window kept as a floor;
* both the report and the reconcile are timed;
* an overrun is logged and counted, entering a run of them collects one
  ``fleet_pass_overran`` alert for the R2-4 relay, and only after
  :data:`MAX_CONSECUTIVE_OVERRUN_PASSES` in a row does the scheduler report
  unhealthy; the scheduler itself carries on to its next interval.

The pass is not interrupted: it has already returned when it is measured.
Nothing here reads or logs a credential, an identifier or a URL.
"""

from __future__ import annotations

import logging
from threading import Lock
from time import monotonic
from typing import TYPE_CHECKING, Final, TypeVar

from creek_mcp.provisioning.budget import AlertKind

if TYPE_CHECKING:
    from collections.abc import Callable

_LOGGER = logging.getLogger(__name__)
_Result = TypeVar("_Result")

FLEET_PASS_BASE_SECONDS: Final[float] = 30.0
"""The part of a pass that does not grow with the fleet.

The organization app listing, the store reads and the alert flush.
"""

FLEET_PASS_SECONDS_PER_ALLOCATION: Final[float] = 3.0
"""The budget for one vault's three serial Fly reads: one second each.

The issue's estimate is 100 to 300 ms per call; a second each leaves room
for a slow but answering provider without hiding one that has stalled.
"""

MAX_CONSECUTIVE_OVERRUN_PASSES: Final[int] = 2
"""Overrun passes in a row after which the scheduler reports unhealthy.

The same bound as a run of provider-unavailable passes (#2195): one slow
pass is alerted, a second in a row turns ``/__fly/health`` red.
"""


def fleet_pass_window_seconds(
    allocations: int, *, configured_seconds: float | None = None
) -> float:
    """Return how long one pass over *allocations* vaults may take.

    Args:
        allocations: The active allocations the pass inventories.
        configured_seconds: A reviewed window that stays the floor (the
            reconcile's interruption window), or ``None``.

    Returns:
        The base plus the per-allocation bound, never below the floor.
    """
    scaled = FLEET_PASS_BASE_SECONDS + FLEET_PASS_SECONDS_PER_ALLOCATION * allocations
    if configured_seconds is None:
        return scaled
    return max(configured_seconds, scaled)


class FleetPassTiming:
    """Time each fleet pass against its scaled window and count overruns.

    Only the scheduler thread records; the health probe reads it through
    :meth:`__call__`.
    """

    def __init__(
        self,
        allocations: Callable[[], int],
        *,
        reconcile_window_seconds: float | None = None,
        clock: Callable[[], float] = monotonic,
    ) -> None:
        """Bind the allocation count, the reconcile's floor and the clock.

        Args:
            allocations: Returns the active allocations a pass will walk.
            reconcile_window_seconds: The reviewed reconcile window.
            clock: A monotonic clock in seconds.
        """
        self._allocations = allocations
        self._reconcile_window_seconds = reconcile_window_seconds
        self._clock = clock
        self._lock = Lock()
        self._consecutive = 0

    @property
    def consecutive_overruns(self) -> int:
        """Return how many fleet passes in a row overran their window."""
        with self._lock:
            return self._consecutive

    def __call__(self) -> bool:
        """Return false once the run of overrun passes reaches the bound."""
        return self.consecutive_overruns < MAX_CONSECUTIVE_OVERRUN_PASSES

    def run(
        self,
        command: str,
        run_pass: Callable[[], _Result],
        collect: Callable[[tuple[str, ...]], None] | None,
    ) -> _Result:
        """Run one *command* pass, then record whether it fit its window.

        Args:
            command: ``report`` or ``reconcile``.
            run_pass: Runs the pass and returns its outcome.
            collect: Hands an alert to the relay, or ``None`` without one.

        Returns:
            What *run_pass* returned; an overrun never changes it.
        """
        floor = self._reconcile_window_seconds if command == "reconcile" else None
        window = fleet_pass_window_seconds(
            self._allocations(), configured_seconds=floor
        )
        started = self._clock()
        result = run_pass()
        elapsed = self._clock() - started
        if elapsed > window:
            self._record_overrun(command, elapsed, window, collect)
        else:
            self._record_in_window()
        return result

    def _record_overrun(
        self,
        command: str,
        elapsed: float,
        window: float,
        collect: Callable[[tuple[str, ...]], None] | None,
    ) -> None:
        """Count one overrun; on entry only, hand *collect* one alert."""
        with self._lock:
            self._consecutive += 1
            consecutive = self._consecutive
        _LOGGER.warning(
            "fleet %s overran its window elapsed=%.1fs window=%.1fs "
            "consecutive=%d bound=%d; the scheduler continues",
            command,
            elapsed,
            window,
            consecutive,
            MAX_CONSECUTIVE_OVERRUN_PASSES,
        )
        if consecutive == 1 and collect is not None:
            collect((AlertKind.FLEET_PASS_OVERRAN.value,))

    def _record_in_window(self) -> None:
        """Clear the run after a pass that fit its window."""
        with self._lock:
            ended = self._consecutive
            self._consecutive = 0
        if ended:
            _LOGGER.info("fleet passes back inside their window after %d", ended)
