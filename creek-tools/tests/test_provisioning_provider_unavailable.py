"""A transient Fly failure in a scheduled fleet pass degrades, never exits (#2195).

Before this, one Fly Machines API timeout, ``429`` or ``5xx`` in the
five-minute fleet report made ``fleet_cli`` exit ``1``; ``_run_fleet_pass``
raised, the scheduler component ended, and the supervisor stopped the edge
and the worker with it. Fly's three-restart cap then left the control Machine
stopped, and with it ``/v1`` routing to every managed vault.

An unavailable pass is now logged, counted and alerted once per episode
through the R2-4 alert relay; the scheduler carries on to its next interval;
repeated unavailability marks the report stale so health fails, while the
edge and the worker keep serving. Misconfiguration still fails fast.
"""

from __future__ import annotations

import logging
from datetime import timedelta
from threading import Event
from typing import TYPE_CHECKING

import httpx
import pytest

from creek_mcp.provisioning import fleet_cli, pilot_cli
from creek_mcp.provisioning.alert_relay import AdmissionGate, AlertRelay
from creek_mcp.provisioning.budget import AlertKind
from creek_mcp.provisioning.pilot_supervisor import PilotSupervisor, SupervisedComponent
from creek_mcp.provisioning.provider_auth import (
    MAX_CONSECUTIVE_UNAVAILABLE_PASSES,
    ProviderAuthState,
    ProviderAvailability,
)
from creek_mcp.provisioning.store import ProvisioningStore
from tests.fly_support import PROVIDER_TOKEN, FakeFlyAPI
from tests.test_provisioning_provider_auth import (
    _NOW,
    _Bundle,
    _ClosingSink,
    _fleet_over,
    _full_pilot_arguments,
    _NoApp,
    _pilot_arguments,
    _Sink,
)

if TYPE_CHECKING:
    import argparse
    from collections.abc import Callable
    from pathlib import Path

_UNAVAILABLE = AlertKind.PROVIDER_UNAVAILABLE.value
_EVENT_WAIT_SECONDS = 10.0
"""A bound on a thread handshake that a passing run never approaches."""
_ONE_SECOND = timedelta(seconds=1)


def _args(tmp_path: Path, *extra: str) -> argparse.Namespace:
    return pilot_cli.build_parser().parse_args([*_pilot_arguments(tmp_path), *extra])


def _relay(args: argparse.Namespace, sink: _Sink) -> AlertRelay:
    return AlertRelay(
        ProvisioningStore(args.database),
        AdmissionGate(),
        sink.deliver,
        backoff_seconds=args.fleet_interval_seconds,
    )


class _TimingOutAPI(FakeFlyAPI):
    """The fake Fly API, plus a read timeout the next *timeouts* inventories meet."""

    def __init__(self, timeouts: int = 0) -> None:
        super().__init__()
        self.timeouts = timeouts
        self.timeouts_seen: list[dict[str, float | None]] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.timeouts_seen.append(request.extensions["timeout"])
        if self.timeouts and request.url.path == "/v1/apps":
            self.timeouts -= 1
            raise httpx.ReadTimeout("synthetic read timeout", request=request)
        return super().handle(request)


# --- The provider-availability state ------------------------------------------


def test_availability_alerts_once_per_episode_and_goes_stale_at_its_bound(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """One alert on entry; ready until the bound; a fresh episode after recovery."""
    state = ProviderAvailability()
    collected: list[tuple[str, ...]] = []
    caplog.set_level(logging.INFO)

    for _ in range(MAX_CONSECUTIVE_UNAVAILABLE_PASSES - 1):
        state.record_unavailable(collected.append)
        assert state() is True
    state.record_unavailable(collected.append)

    assert state() is False
    assert state.consecutive_unavailable == MAX_CONSECUTIVE_UNAVAILABLE_PASSES
    assert collected == [(_UNAVAILABLE,)]
    state.record_available()
    assert state() is True
    assert state.consecutive_unavailable == 0
    state.record_unavailable(collected.append)
    assert collected == [(_UNAVAILABLE,), (_UNAVAILABLE,)]
    messages = [record.getMessage() for record in caplog.records]
    assert sum("provider unavailable" in m for m in messages) == (
        MAX_CONSECUTIVE_UNAVAILABLE_PASSES + 1
    )
    assert sum("provider available again" in m for m in messages) == 1


def test_the_bound_is_small_and_named() -> None:
    """A run of unavailable passes turns health red well inside an hour."""
    assert 1 <= MAX_CONSECUTIVE_UNAVAILABLE_PASSES <= 3


def test_freshness_is_stale_once_availability_reaches_its_bound() -> None:
    """A report fresh by age is still stale while the provider stays unavailable."""
    availability = ProviderAvailability()
    freshness = pilot_cli._FleetFreshness(60, availability)
    freshness.mark()

    for _ in range(MAX_CONSECUTIVE_UNAVAILABLE_PASSES):
        assert freshness() is True
        availability.record_unavailable(lambda _kinds: None)

    assert freshness() is False
    availability.record_available()
    assert freshness() is True


# --- The fleet pass uses an explicit provider timeout -------------------------


def test_the_fleet_pass_client_takes_the_router_provider_timeout(
    tmp_path: Path,
) -> None:
    """``--provider-timeout-seconds`` bounds every fleet call, as it does routing."""
    args = _args(tmp_path, "--provider-timeout-seconds", "7.5")
    api = _TimingOutAPI()
    arguments = pilot_cli._fleet_arguments(args)

    code = _fleet_over(api, fleet_cli.main)(arguments, emit_output=False)

    assert code == 0
    assert arguments[arguments.index("--provider-timeout-seconds") + 1] == "7.5"
    assert api.timeouts_seen
    assert all(
        timeout == {"connect": 7.5, "read": 7.5, "write": 7.5, "pool": 7.5}
        for timeout in api.timeouts_seen
    )


def test_the_standalone_fleet_cli_defaults_to_a_bounded_timeout(
    tmp_path: Path,
) -> None:
    """An operator's own ``fleet report`` is bounded too, never unbounded."""
    api = _TimingOutAPI()
    arguments = pilot_cli._fleet_arguments(_args(tmp_path))
    flag = arguments.index("--provider-timeout-seconds")
    del arguments[flag : flag + 2]

    assert _fleet_over(api, fleet_cli.main)(arguments, emit_output=False) == 0

    assert api.timeouts_seen
    assert all(timeout["read"] is not None for timeout in api.timeouts_seen)


def test_a_read_timeout_is_a_provider_outage_not_a_crash(tmp_path: Path) -> None:
    """The fleet CLI names a timeout exit ``1``, its provider-unavailable code."""
    api = _TimingOutAPI(timeouts=1)

    code = _fleet_over(api, fleet_cli.main)(
        pilot_cli._fleet_arguments(_args(tmp_path)), emit_output=False
    )

    assert code == fleet_cli.EXIT_PROVIDER_UNAVAILABLE == 1


# --- The scheduler degrades instead of exiting --------------------------------


def test_a_timeout_and_a_503_alert_once_and_the_scheduler_carries_on(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two unavailable reports, then a clean one: one alert, no raise, fresh again."""
    args = _args(tmp_path)
    api = _TimingOutAPI(timeouts=1)
    sink = _Sink()
    availability = ProviderAvailability()
    provider = ProviderAuthState()
    freshness = pilot_cli._FleetFreshness(60, availability)
    stop = Event()
    fleet = _fleet_over(api, fleet_cli.main)
    codes: list[int] = []

    def scripted(arguments: list[str], **kwargs: object) -> int:
        if len(codes) == 1:
            api.fail_once("GET", "/v1/apps", status=503)
        if len(codes) == 2:
            stop.set()
        codes.append(fleet(arguments, **kwargs))
        return codes[-1]

    monkeypatch.setattr(pilot_cli.fleet_cli, "main", scripted)

    pilot_cli._run_scheduler(
        args, stop, freshness, _relay(args, sink), provider, availability=availability
    )

    assert codes == [1, 1, 0]
    assert sink.delivered == [(_UNAVAILABLE,)]
    assert availability() is True
    assert freshness() is True
    assert provider() is True


def test_a_run_of_unavailable_reports_marks_the_report_stale(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fresh after a clean pass, stale at the bound, fresh at the next clean pass."""
    args = _args(tmp_path)
    availability = ProviderAvailability()
    freshness = pilot_cli._FleetFreshness(60, availability)
    stop = Event()
    script = [0, *([1] * MAX_CONSECUTIVE_UNAVAILABLE_PASSES), 0]
    fresh_before: list[bool] = []

    def fake_main(_arguments: list[str], **_kwargs: object) -> int:
        fresh_before.append(freshness())
        if len(fresh_before) == len(script):
            stop.set()
        return script[len(fresh_before) - 1]

    monkeypatch.setattr(pilot_cli.fleet_cli, "main", fake_main)

    pilot_cli._run_scheduler(
        args,
        stop,
        freshness,
        _relay(args, _Sink()),
        ProviderAuthState(),
        availability=availability,
    )

    assert (
        fresh_before
        == [
            False,
            *([True] * MAX_CONSECUTIVE_UNAVAILABLE_PASSES),
            False,
        ][: len(script)]
    )
    assert freshness() is True


def test_an_unavailable_report_skips_reconcile_until_a_report_completes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reconcile never runs on the inventory of a pass that could not read it."""
    args = _args(
        tmp_path,
        "--reconcile-interval-seconds",
        "10",
        "--reconcile-interruption-window-seconds",
        "3",
    )
    stop = Event()
    commands: list[str] = []
    reports = iter((1, 0))

    def fake_main(arguments: list[str], **_kwargs: object) -> int:
        commands.append(arguments[0])
        if arguments[0] == "reconcile":
            stop.set()
            return 0
        return next(reports)

    # Reconcile is already due at the first report: start 0, due at 10.
    clock = iter((0.0, 20.0, 20.0, 20.0, 21.0))
    monkeypatch.setattr(pilot_cli, "monotonic", lambda: next(clock))
    monkeypatch.setattr(pilot_cli.fleet_cli, "main", fake_main)

    pilot_cli._run_scheduler(
        args,
        stop,
        None,
        _relay(args, _Sink()),
        ProviderAuthState(),
        availability=ProviderAvailability(),
    )

    assert commands == ["report", "report", "reconcile"]


def test_an_unavailable_reconcile_is_retried_after_the_next_report(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A repair that could not run stays due rather than waiting out its cadence."""
    args = _args(
        tmp_path,
        "--reconcile-interval-seconds",
        "10",
        "--reconcile-interruption-window-seconds",
        "3",
    )
    stop = Event()
    commands: list[str] = []
    reconciles = iter((1, 0))
    sink = _Sink()

    def fake_main(arguments: list[str], **_kwargs: object) -> int:
        commands.append(arguments[0])
        if arguments[0] == "reconcile":
            code = next(reconciles)
            if code == 0:
                stop.set()
            return code
        return 0

    # start 0 (due 10); first report at 10 reconciles (fails, 10->11); the
    # second report at 12 finds it still due, well inside the 10 s cadence.
    clock = iter((0.0, 10.0, 10.0, 11.0, 12.0, 12.0, 12.5))
    monkeypatch.setattr(pilot_cli, "monotonic", lambda: next(clock))
    monkeypatch.setattr(pilot_cli.fleet_cli, "main", fake_main)

    pilot_cli._run_scheduler(
        args,
        stop,
        None,
        _relay(args, sink),
        ProviderAuthState(),
        availability=ProviderAvailability(),
    )

    assert commands == ["report", "reconcile", "report", "reconcile"]
    assert sink.delivered == [(_UNAVAILABLE,)]


# --- What still fails fast ----------------------------------------------------


@pytest.mark.parametrize(("alerts", "availability"), [(False, True), (True, False)])
def test_unavailability_without_the_degrade_machinery_still_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    alerts: bool,
    availability: bool,
) -> None:
    """With no relay to alert through or no state to hold, exit 1 still fails."""
    args = _args(tmp_path)
    monkeypatch.setattr(
        pilot_cli.fleet_cli,
        "main",
        lambda *_a, **_kw: fleet_cli.EXIT_PROVIDER_UNAVAILABLE,
    )

    with pytest.raises(RuntimeError, match="not clean"):
        pilot_cli._run_scheduler(
            args,
            Event(),
            None,
            _relay(args, _Sink()) if alerts else None,
            ProviderAuthState(),
            availability=ProviderAvailability() if availability else None,
        )


def test_misconfiguration_still_stops_the_scheduler(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An invalid policy or an expired token exits ``2`` through argparse, as before."""
    args = _args(tmp_path)

    def misconfigured(*_args: object, **_kwargs: object) -> int:
        raise SystemExit(2)

    monkeypatch.setattr(pilot_cli.fleet_cli, "main", misconfigured)

    with pytest.raises(SystemExit):
        pilot_cli._run_scheduler(
            args,
            Event(),
            None,
            _relay(args, _Sink()),
            ProviderAuthState(),
            availability=ProviderAvailability(),
        )


def test_an_expired_token_still_fails_the_real_pass(tmp_path: Path) -> None:
    """The recorded expiry is judged before any provider call; it is not an outage."""
    args = _args(tmp_path)
    args.fly_token_expires_at = _NOW.isoformat()

    with pytest.raises(SystemExit):
        _fleet_over(_TimingOutAPI(), fleet_cli.main)(
            pilot_cli._fleet_arguments(args), emit_output=False
        )


# --- The supervisor keeps the edge up -----------------------------------------


def test_a_failing_scheduler_pass_leaves_the_edge_and_worker_running(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The issue's reproduction, under the real supervisor: nothing stops."""
    args = _args(tmp_path)
    sink = _Sink()
    availability = ProviderAvailability()
    api = _TimingOutAPI(timeouts=MAX_CONSECUTIVE_UNAVAILABLE_PASSES)
    fleet = _fleet_over(api, fleet_cli.main)
    observed = Event()
    finish = Event()
    supervisor_ref: list[PilotSupervisor] = []
    states: list[tuple[bool, bool, bool]] = []

    def scripted(arguments: list[str], **kwargs: object) -> int:
        code = fleet(arguments, **kwargs)
        if code == 0:
            supervisor = supervisor_ref[0]
            threads = supervisor._threads
            states.append(
                (
                    supervisor.failed,
                    threads["edge"].is_alive(),
                    threads["worker"].is_alive(),
                )
            )
            observed.set()
            finish.wait(_EVENT_WAIT_SECONDS)
        return code

    monkeypatch.setattr(pilot_cli.fleet_cli, "main", scripted)
    supervisor = PilotSupervisor(
        (
            SupervisedComponent("edge", lambda stop: stop.wait()),
            SupervisedComponent("worker", lambda stop: stop.wait()),
            SupervisedComponent(
                "scheduler",
                lambda stop: pilot_cli._run_scheduler(
                    args,
                    stop,
                    None,
                    _relay(args, sink),
                    ProviderAuthState(),
                    availability=availability,
                ),
            ),
        )
    )
    supervisor_ref.append(supervisor)

    supervisor.start()
    assert observed.wait(_EVENT_WAIT_SECONDS)
    supervisor.request_stop()
    finish.set()
    supervisor.stop(timeout=_EVENT_WAIT_SECONDS)

    assert states == [(False, True, True)]
    assert supervisor.failed is False
    assert sink.delivered == [(_UNAVAILABLE,)]


# --- Composition wires the state into health ----------------------------------


def test_composition_turns_health_red_at_the_bound_and_keeps_admission(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unavailability fails the scheduler's readiness, never admission or claims."""
    parser = pilot_cli.build_parser()
    args = parser.parse_args(_full_pilot_arguments(tmp_path))
    gates: list[Callable[[], bool]] = []

    def fake_control(
        _namespace: object,
        _parser: object,
        *,
        admission_gate: Callable[[], bool],
    ) -> object:
        gates.append(admission_gate)
        return _NoApp()

    monkeypatch.setattr(pilot_cli.control_cli, "compose", fake_control)
    monkeypatch.setattr(
        pilot_cli.worker_cli,
        "compose",
        lambda *_a, **_kw: _Bundle(minimum_claim_validity=_ONE_SECOND),
    )
    monkeypatch.setattr(
        pilot_cli.routing_cli,
        "compose_replay",
        lambda *_a: _Bundle(minimum_route_validity=_ONE_SECOND),
    )
    monkeypatch.setattr(pilot_cli, "HttpFleetAlertSink", _ClosingSink)

    bundle = pilot_cli.compose(args, parser)
    scheduler = bundle.supervisor._components[2]
    availability = bundle.provider_availability
    assert availability is not None
    for _ in range(MAX_CONSECUTIVE_UNAVAILABLE_PASSES):
        availability.record_unavailable(lambda _kinds: None)

    assert scheduler.ready() is False
    assert gates[0]() is True
    assert PROVIDER_TOKEN not in repr(bundle)
    bundle.close()
