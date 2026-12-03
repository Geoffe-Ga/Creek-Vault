"""A fleet pass that overruns its window is reported, never fatal (#2207).

Before this, the hourly reconcile raised once it took longer than the fixed
120-second window, which ended the scheduler and, through the supervisor,
the edge and the worker with it. At 100 vaults a pass is 301 serial Fly
reads, so a slow provider alone could stop routing to every vault. Now the
window scales with the allocations a pass walks (named constants), both the
report and the reconcile are timed, and an overrun is logged, counted,
alerted once per episode through the R2-4 relay and, after a run of them,
fails health, while the scheduler carries on.
"""

from __future__ import annotations

import logging
from collections import Counter
from threading import Event
from typing import TYPE_CHECKING

import pytest

from creek_mcp.provisioning import fleet_cli, pilot_cli
from creek_mcp.provisioning.budget import AlertKind
from creek_mcp.provisioning.fleet_pass_timing import (
    FLEET_PASS_BASE_SECONDS,
    FLEET_PASS_SECONDS_PER_ALLOCATION,
    MAX_CONSECUTIVE_OVERRUN_PASSES,
    FleetPassTiming,
    fleet_pass_window_seconds,
)
from creek_mcp.provisioning.provider_auth import ProviderAuthState, ProviderAvailability
from creek_mcp.provisioning.store import ProvisioningStore
from creek_mcp.provisioning.worker import ProvisioningWorker
from tests.fly_support import PROVIDER_TOKEN, FakeFlyAPI, fly_driver
from tests.test_provisioning_fleet_cli import FakeOneTimeHandoff
from tests.test_provisioning_provider_auth import (
    _NOW,
    _Bundle,
    _ClosingSink,
    _fleet_over,
    _full_pilot_arguments,
    _NoApp,
    _Sink,
)
from tests.test_provisioning_provider_unavailable import _args, _relay

if TYPE_CHECKING:
    import argparse
    from collections.abc import Callable
    from pathlib import Path

    import httpx

_OVERRAN = AlertKind.FLEET_PASS_OVERRAN.value
_FLEET_SIZE = 100
"""The fleet the owner asked the next version to carry (epic #2188)."""
_FLY_READS_PER_VAULT = 3
"""One app, one Machines and one volumes read per vault, plus one org listing."""
_SLOW_CALL_SECONDS = 1.0
"""A slow but answering Fly API: 301 reads take 301 s, far past 120 s."""
_STALLED_CALL_SECONDS = 2.0
"""Slower than the per-allocation bound budgets: 301 reads take 602 s."""


class _Clock:
    """A monotonic clock that moves only when the fake provider answers."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class _SlowFlyAPI(FakeFlyAPI):
    """The fake Fly API, answering every request *seconds* late on *clock*."""

    def __init__(self, clock: _Clock, seconds: float) -> None:
        super().__init__()
        self.clock = clock
        self.seconds = seconds

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.clock.now += self.seconds
        return super().handle(request)


def _fleet(args: argparse.Namespace, api: FakeFlyAPI, size: int) -> None:
    """Provision *size* vaults into the pilot's store and the fake provider."""
    store = ProvisioningStore(args.database)
    driver = fly_driver(api)
    for number in range(size):
        store.submit(
            f"activation-load-{number:03d}",
            f"consumer-load-{number:03d}",
            requester_identity="adepthood",
            now=_NOW,
        )
        assert ProvisioningWorker(store, driver, FakeOneTimeHandoff()).run_once(
            now=_NOW
        )
    api.requests.clear()


def _timing(args: argparse.Namespace, clock: Callable[[], float]) -> FleetPassTiming:
    store = ProvisioningStore(args.database)
    return FleetPassTiming(
        lambda: store.count_allocations(active_only=True),
        reconcile_window_seconds=args.reconcile_interruption_window_seconds,
        clock=clock,
    )


# --- The window and its constants ----------------------------------------------


def test_the_window_scales_with_the_allocations_a_pass_walks() -> None:
    """Base plus a per-allocation bound; the configured window is a floor."""
    assert fleet_pass_window_seconds(0) == FLEET_PASS_BASE_SECONDS
    assert fleet_pass_window_seconds(100) == (
        FLEET_PASS_BASE_SECONDS + 100 * FLEET_PASS_SECONDS_PER_ALLOCATION
    )
    assert fleet_pass_window_seconds(1, configured_seconds=120.0) == 120.0
    assert fleet_pass_window_seconds(100, configured_seconds=120.0) == (
        fleet_pass_window_seconds(100)
    )


def test_the_bounds_are_named_and_cover_the_serial_inventory() -> None:
    """Each vault's three serial Fly reads fit its per-allocation bound."""
    assert FLEET_PASS_SECONDS_PER_ALLOCATION >= _FLY_READS_PER_VAULT * 0.3
    assert FLEET_PASS_BASE_SECONDS > 0
    assert 1 <= MAX_CONSECUTIVE_OVERRUN_PASSES <= 3
    # The fifteen-vault release cap still fits the reviewed 120 s window.
    assert fleet_pass_window_seconds(15) <= 120.0


# --- The overrun state ------------------------------------------------------------


def test_an_overrun_alerts_once_per_episode_and_fails_health_at_its_bound(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """One alert on entry; healthy until the bound; recovery starts a new episode."""
    clock = _Clock()
    timing = FleetPassTiming(lambda: 0, clock=clock)
    collected: list[tuple[str, ...]] = []
    caplog.set_level(logging.INFO)

    def late() -> str:
        clock.now += FLEET_PASS_BASE_SECONDS + 1
        return "done"

    for _ in range(MAX_CONSECUTIVE_OVERRUN_PASSES - 1):
        assert timing.run("report", late, collected.append) == "done"
        assert timing() is True
    timing.run("reconcile", late, collected.append)

    assert timing() is False
    assert timing.consecutive_overruns == MAX_CONSECUTIVE_OVERRUN_PASSES
    assert collected == [(_OVERRAN,)]
    timing.run("report", lambda: "fast", collected.append)
    assert timing() is True
    assert timing.consecutive_overruns == 0
    timing.run("report", late, collected.append)
    assert collected == [(_OVERRAN,), (_OVERRAN,)]
    messages = [record.getMessage() for record in caplog.records]
    assert sum("overran its window" in m for m in messages) == (
        MAX_CONSECUTIVE_OVERRUN_PASSES + 1
    )
    assert sum("fleet passes back inside their window" in m for m in messages) == 1


def test_an_overrun_without_a_relay_is_still_counted() -> None:
    """With nothing to alert through, the run still reaches health."""
    clock = _Clock()
    timing = FleetPassTiming(lambda: 0, clock=clock)

    def late() -> None:
        clock.now += FLEET_PASS_BASE_SECONDS + 1

    for _ in range(MAX_CONSECUTIVE_OVERRUN_PASSES):
        timing.run("report", late, None)

    assert timing() is False


def test_the_reconcile_keeps_its_configured_window_as_a_floor() -> None:
    """A repair inside the reviewed 120 s is no overrun, even at zero vaults."""
    clock = _Clock()
    timing = FleetPassTiming(lambda: 0, reconcile_window_seconds=120.0, clock=clock)
    collected: list[tuple[str, ...]] = []

    def took(seconds: float) -> Callable[[], None]:
        def run() -> None:
            clock.now += seconds

        return run

    timing.run("reconcile", took(100.0), collected.append)
    assert collected == []
    timing.run("report", took(100.0), collected.append)
    assert collected == [(_OVERRAN,)]


# --- The scheduler ----------------------------------------------------------------


def test_a_late_reconcile_is_alerted_and_the_scheduler_carries_on(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The overrun that used to raise is alerted once and the next report runs."""
    args = _args(
        tmp_path,
        "--reconcile-interval-seconds",
        "10",
        "--reconcile-interruption-window-seconds",
        "3",
    )
    stop = Event()
    commands: list[str] = []
    clock = _Clock()
    sink = _Sink()

    def fake_main(arguments: list[str], **_kwargs: object) -> int:
        commands.append(arguments[0])
        if arguments[0] == "reconcile":
            clock.now += FLEET_PASS_BASE_SECONDS + 4
        if len(commands) == 3:
            stop.set()
        return 0

    scheduler_clock = iter((0.0, 10.0, 11.0))
    monkeypatch.setattr(pilot_cli, "monotonic", lambda: next(scheduler_clock))
    monkeypatch.setattr(pilot_cli.fleet_cli, "main", fake_main)
    timing = _timing(args, clock)

    pilot_cli._run_scheduler(
        args,
        stop,
        None,
        _relay(args, sink),
        ProviderAuthState(),
        availability=ProviderAvailability(),
        timing=timing,
    )

    assert commands == ["report", "reconcile", "report"]
    assert sink.delivered == [(_OVERRAN,)]
    assert timing.consecutive_overruns == 0


@pytest.mark.parametrize(
    ("seconds", "overruns", "delivered"),
    [
        (_SLOW_CALL_SECONDS, 0, []),
        (_STALLED_CALL_SECONDS, 2, [(_OVERRAN,)]),
    ],
    ids=["slow-inside-the-scaled-window", "stalled-past-it"],
)
def test_one_hundred_vaults_against_a_slow_provider_complete_without_stopping(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    seconds: float,
    overruns: int,
    delivered: list[tuple[str, ...]],
) -> None:
    """The acceptance test: a real report and reconcile at 100 allocations."""
    args = _args(
        tmp_path,
        "--reconcile-interval-seconds",
        "3600",
        "--reconcile-interruption-window-seconds",
        "120",
    )
    clock = _Clock()
    api = _SlowFlyAPI(clock, seconds)
    _fleet(args, api, _FLEET_SIZE)
    stop = Event()
    commands: list[str] = []
    real = _fleet_over(api, fleet_cli.main)

    def counted(
        arguments: list[str],
        *,
        emit_output: bool = True,
        alert_sink: Callable[[tuple[str, ...]], None] | None = None,
    ) -> int:
        commands.append(arguments[0])
        if arguments[0] == "reconcile":
            stop.set()
        return real(arguments, emit_output=emit_output, alert_sink=alert_sink)

    # Reconcile is due at the first report: start 0, due 3600, report at 3600.
    scheduler_clock = iter((0.0, 3600.0))
    monkeypatch.setattr(pilot_cli, "monotonic", lambda: next(scheduler_clock))
    monkeypatch.setattr(pilot_cli.fleet_cli, "main", counted)
    sink = _Sink()
    timing = _timing(args, clock)

    pilot_cli._run_scheduler(
        args,
        stop,
        None,
        _relay(args, sink),
        ProviderAuthState(),
        availability=ProviderAvailability(),
        timing=timing,
    )

    assert commands == ["report", "reconcile"]
    reads = Counter(method for method, _ in api.requests)
    assert reads == {"GET": 2 * (1 + _FLY_READS_PER_VAULT * _FLEET_SIZE)}
    assert timing.consecutive_overruns == overruns
    assert [batch for batch in sink.delivered if _OVERRAN in batch] == delivered


# --- Composition -------------------------------------------------------------------


def test_composition_times_every_pass_and_wires_overruns_into_health(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The composed scheduler receives the timing, and its run reaches health."""
    parser = pilot_cli.build_parser()
    args = parser.parse_args(_full_pilot_arguments(tmp_path))
    monkeypatch.setattr(pilot_cli.control_cli, "compose", lambda *_a, **_kw: _NoApp())
    monkeypatch.setattr(pilot_cli.worker_cli, "compose", lambda *_a, **_kw: _Bundle())
    monkeypatch.setattr(pilot_cli.routing_cli, "compose_replay", lambda *_a: _Bundle())
    monkeypatch.setattr(pilot_cli, "HttpFleetAlertSink", _ClosingSink)
    probes: list[Callable[[], bool]] = []
    freshness = pilot_cli._FleetFreshness

    def recording(
        maximum_age_seconds: float, availability: Callable[[], bool] | None = None
    ) -> pilot_cli._FleetFreshness:
        assert availability is not None
        probes.append(availability)
        return freshness(maximum_age_seconds, availability)

    monkeypatch.setattr(pilot_cli, "_FleetFreshness", recording)
    received: dict[str, object] = {}
    monkeypatch.setattr(
        pilot_cli, "_run_scheduler", lambda *_a, **kwargs: received.update(kwargs)
    )

    bundle = pilot_cli.compose(args, parser)
    bundle.supervisor._components[2].run(Event())
    timing = bundle.fleet_pass_timing

    assert timing is not None
    assert received["timing"] is timing
    assert probes[0]() is True
    for _ in range(MAX_CONSECUTIVE_OVERRUN_PASSES):
        timing._record_overrun("report", 1.0, 0.0, None)
    assert probes[0]() is False
    assert PROVIDER_TOKEN not in repr(bundle)
    bundle.close()
