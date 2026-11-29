"""Hold a long pass to a CPU duty cycle, so it cannot drain a shared core.

A managed vault runs on a Fly ``shared-cpu-1x`` Machine, which is guaranteed
6.25% of one core and spends a small burst balance above that. A whole-vault
classify pass that ran flat out spent the balance within minutes; from then on
the Machine was throttled to ~90% of wall time, every ``/v1`` request crossed
its caller's timeout, and the vault read as offline (incident 2026-11-29, R1
and R3). Removing wasted work lowers the pass's CPU per fragment but cannot
bring an unbounded loop under a fixed budget; this does.

:class:`CpuPacer` measures the **process's** CPU time — the pass's worker
threads and the ``/v1`` request threads together — against wall time, and
sleeps the calling thread until the ratio is back under the duty cycle. So the
pass yields to request work rather than competing with it, and a pass that is
mostly waiting on the network is never slowed at all.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:
    from collections.abc import Callable

MANAGED_VAULT_CPU_DUTY_CYCLE: Final[float] = 0.05
"""The share of one core a managed vault's background pass may use.

Below the ``shared-cpu-1x`` baseline of 6.25%, leaving the difference for the
``/v1`` requests that arrive while the pass runs.
"""

_DEFAULT_WINDOW_SECONDS: Final[float] = 10.0
_DEFAULT_MAX_SLEEP_SECONDS: Final[float] = 5.0


@dataclass
class CpuPacer:
    """Sleep the caller whenever the process has outrun its CPU duty cycle.

    The ratio is taken over a rolling window: once a window has elapsed with
    no debt outstanding, the reference point moves to now, so credit earned
    while the pass waited on the network cannot be spent later as a burst.
    Each sleep is capped, so a process whose *other* threads alone exceed the
    budget still makes progress rather than stalling forever.

    Safe to call from many worker threads at once: every thread that finds
    the process in debt sleeps off the same debt, which is what pauses the
    pass as a whole.

    Attributes:
        duty_cycle: The share of one core the process may use, in ``(0, 1]``.
        window_seconds: How long a debt-free window lasts before it resets.
        max_sleep_seconds: The longest single sleep.
        cpu_clock: Process CPU seconds (injectable for tests).
        wall_clock: Monotonic wall seconds (injectable for tests).
        sleep: The sleep function (injectable for tests).
    """

    duty_cycle: float
    window_seconds: float = _DEFAULT_WINDOW_SECONDS
    max_sleep_seconds: float = _DEFAULT_MAX_SLEEP_SECONDS
    cpu_clock: Callable[[], float] = time.process_time
    wall_clock: Callable[[], float] = time.monotonic
    sleep: Callable[[float], None] = time.sleep
    _lock: threading.Lock = field(default_factory=threading.Lock, init=False)
    _cpu_origin: float = field(default=0.0, init=False)
    _wall_origin: float = field(default=0.0, init=False)

    def __post_init__(self) -> None:
        """Validate the duty cycle and start the first window now.

        Raises:
            ValueError: When *duty_cycle* is not in ``(0, 1]``.
        """
        if not 0.0 < self.duty_cycle <= 1.0:
            msg = f"duty_cycle must be in (0, 1], got {self.duty_cycle!r}"
            raise ValueError(msg)
        self._cpu_origin = self.cpu_clock()
        self._wall_origin = self.wall_clock()

    def pace(self) -> float:
        """Sleep off any CPU debt the process has run up; return the sleep.

        Returns:
            The seconds slept, ``0.0`` when the process is within budget.
        """
        owed = self._owed()
        if owed <= 0.0:
            return 0.0
        slept = min(owed, self.max_sleep_seconds)
        self.sleep(slept)
        return slept

    def _owed(self) -> float:
        """Return the wall seconds the process is behind its budget."""
        with self._lock:
            cpu_now = self.cpu_clock()
            wall_now = self.wall_clock()
            used = cpu_now - self._cpu_origin
            elapsed = wall_now - self._wall_origin
            owed = used / self.duty_cycle - elapsed
            if owed <= 0.0 and elapsed >= self.window_seconds:
                self._cpu_origin = cpu_now
                self._wall_origin = wall_now
            return owed
