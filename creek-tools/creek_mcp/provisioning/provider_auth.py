"""Degrade instead of exiting when the Fly provider refuses the credential (#1866).

Owner decision R2-4 (2026-10-27) reads: *"When the alert channel fails: keep
routing, retry alerts, refuse new activations."*  Issue #1866 extends that
degrade-don't-exit posture to a ``401`` or ``403`` from the Fly Machines API.

Before it, a revoked org token made every scheduled report exit ``1``; the
scheduler raised, the supervisor stopped every peer, and Fly's restart cap
left the control Machine *stopped*, so callers met a ten-second connect
timeout instead of a fast typed ``503`` and nobody was told.

:class:`ProviderAuthState` is the ``provider_auth_failed`` flag the pilot
holds instead.  While it is set:

* the control plane refuses new activations (it is one of the admission
  probes beside the R2-4 alert gate);
* the worker claims nothing, so no create and no deletion runs against an
  unverified provider;
* the scheduler component reports not-ready, so ``/__fly/health`` is ``503``;
* the edge keeps serving: a routed request still meets the provider refusal
  and answers the existing fast ``503 temporarily_unavailable``.

Entering the state collects exactly one ``provider_credential_rejected``
alert; the R2-4 :class:`~creek_mcp.provisioning.alert_relay.AlertRelay`
retains and retries it if the sink is down.  The first provider-authoritative
report that succeeds clears the state.  Nothing here reads, logs, or forwards
token material, provider identifiers, or URLs.

:class:`ProviderAvailability` does the same for a *transient* provider
failure (#2195): a timeout, ``429`` or ``5xx`` that made a scheduled fleet
pass exit "provider unavailable".  Before it, that exit raised out of the
scheduler and the supervisor stopped the edge and the worker with it, so a
provider blip in a housekeeping pass became an outage of every vault.  Now
each such pass is logged and counted, entering the episode collects one
``provider_unavailable`` alert, and the scheduler waits for its next
interval.  Admission and claims are untouched: a provider call they make
meets the same outage and fails retryably on its own.  Only after
:data:`MAX_CONSECUTIVE_UNAVAILABLE_PASSES` in a row does the fleet report
count as stale, so ``/__fly/health`` turns ``503`` while the edge and the
worker keep serving.
"""

from __future__ import annotations

import logging
from threading import Event, Lock
from typing import TYPE_CHECKING, Final

from creek_mcp.provisioning.budget import AlertKind

if TYPE_CHECKING:
    from collections.abc import Callable

_LOGGER = logging.getLogger(__name__)

MAX_CONSECUTIVE_UNAVAILABLE_PASSES: Final[int] = 2
"""Unavailable fleet passes in a row after which the fleet report is stale.

Two five-minute passes: the same ten minutes the report's age bound allows,
so a provider that stays unreachable fails health as promptly as a stalled
scheduler does, and a single blip never does.
"""


class ProviderAuthState:
    """A thread-safe ``provider_auth_failed`` flag; clear until a refusal.

    Only the scheduler thread records; the control plane, worker, and health
    probe read it through :meth:`__call__`.
    """

    def __init__(self) -> None:
        """Start clear: only an observed provider refusal sets the flag."""
        self._failed = Event()

    @property
    def provider_auth_failed(self) -> bool:
        """Return whether the provider last refused the pilot's credential."""
        return self._failed.is_set()

    def __call__(self) -> bool:
        """Answer the ``() -> bool`` admission, claim, and readiness probes."""
        return not self._failed.is_set()

    def record_failure(self, collect: Callable[[tuple[str, ...]], None]) -> None:
        """Set the flag; on entry only, log once and hand *collect* one alert."""
        if self._failed.is_set():
            return
        self._failed.set()
        _LOGGER.error(
            "provider refused the pilot credential; provider_auth_failed set, "
            "new activations and provider claims refused, health unavailable"
        )
        collect((AlertKind.PROVIDER_CREDENTIAL_REJECTED.value,))

    def record_success(self) -> None:
        """Clear the flag after a provider-authoritative report succeeded."""
        if not self._failed.is_set():
            return
        self._failed.clear()
        _LOGGER.info("provider authentication recovered; provider_auth_failed clear")


class ProviderAvailability:
    """Count consecutive provider-unavailable fleet passes (#2195).

    Only the scheduler thread records; the health probe reads it through
    :meth:`__call__`.
    """

    def __init__(self) -> None:
        """Start available: only an observed unavailable pass counts."""
        self._lock = Lock()
        self._consecutive = 0

    @property
    def consecutive_unavailable(self) -> int:
        """Return how many fleet passes in a row met an unavailable provider."""
        with self._lock:
            return self._consecutive

    def __call__(self) -> bool:
        """Return false once the run of unavailable passes reaches the bound."""
        return self.consecutive_unavailable < MAX_CONSECUTIVE_UNAVAILABLE_PASSES

    def record_unavailable(self, collect: Callable[[tuple[str, ...]], None]) -> None:
        """Count one unavailable pass; on entry only, hand *collect* one alert."""
        with self._lock:
            self._consecutive += 1
            consecutive = self._consecutive
        _LOGGER.warning(
            "fleet pass found the provider unavailable consecutive=%d bound=%d; "
            "routing continues and the pass is retried next interval",
            consecutive,
            MAX_CONSECUTIVE_UNAVAILABLE_PASSES,
        )
        if consecutive == 1:
            collect((AlertKind.PROVIDER_UNAVAILABLE.value,))

    def record_available(self) -> None:
        """Clear the run after a pass the provider answered."""
        with self._lock:
            ended = self._consecutive
            self._consecutive = 0
        if ended:
            _LOGGER.info("fleet provider available again after %d pass(es)", ended)
