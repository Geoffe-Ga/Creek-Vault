"""Single-Machine Fly composition for the bounded managed-vault pilot."""

from __future__ import annotations

import argparse
import functools
import logging
import math
import os
import signal
from dataclasses import dataclass, field
from datetime import timedelta
from enum import Enum
from ipaddress import IPv4Address
from pathlib import Path
from threading import Event, Lock, Thread
from time import monotonic
from typing import TYPE_CHECKING, Final

import uvicorn

from creek_mcp.httpapi.app import ROUTING_MISS_STATUS
from creek_mcp.provisioning import cli as control_cli
from creek_mcp.provisioning import (
    fleet_cli,
    release_converge,
    routing_cli,
    worker_cli,
)
from creek_mcp.provisioning.alert_relay import AdmissionGate, AlertRelay
from creek_mcp.provisioning.fleet_pass_timing import FleetPassTiming
from creek_mcp.provisioning.fly_machine_size import add_fly_machine_size_arguments
from creek_mcp.provisioning.models import mcp_resource_url, public_vault_url
from creek_mcp.provisioning.pilot_alerts import HttpFleetAlertSink
from creek_mcp.provisioning.pilot_control import (
    ASGIApp,
    build_edge_application,
    validate_fly_runtime,
)
from creek_mcp.provisioning.pilot_supervisor import (
    PilotSupervisor,
    SupervisedComponent,
)
from creek_mcp.provisioning.production_secrets import ReadOnlyFlySecretManager
from creek_mcp.provisioning.provider_auth import (
    ProviderAuthState,
    ProviderAvailability,
)
from creek_mcp.provisioning.store import ProvisioningStore
from creek_mcp.provisioning.vault_alert_pull import (
    DeferredSecretReader,
    FlyVaultAlertTargets,
    HttpVaultAlertEndpoint,
    VaultAlertCollector,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from creek_mcp.provisioning.fly import FlyProviderDriver
    from creek_mcp.provisioning.reconcile import RuntimeSecretHealth
    from creek_mcp.provisioning.store import ActivationAdmissionPolicy

_LOGGER = logging.getLogger(__name__)
# The generic CLIs keep their non-loopback TLS refusal. This dedicated Fly-only
# listener binds the Machine interface behind the exact edge-header gate.
_HOST: Final[str] = str(IPv4Address(0))
_PORT: Final[int] = 8080
# Owner decision R2-3: the managed-vault release admits at most fifteen live
# vaults. Operators may run tighter; the parser refuses anything looser.
_RELEASE_MAX_LIVE_ALLOCATIONS: Final[int] = 15
_REPLAY_BODY_CEILING: Final[int] = 1024 * 1024
_FLY_KILL_TIMEOUT_SECONDS: Final[float] = 300.0
_FLEET_CLEAN: Final[int] = 0
_FLEET_ALERTS: Final[int] = 3
_FLEET_PROVIDER_AUTH_FAILED: Final[int] = fleet_cli.EXIT_PROVIDER_AUTH_FAILED
_FLEET_PROVIDER_UNAVAILABLE: Final[int] = fleet_cli.EXIT_PROVIDER_UNAVAILABLE
# #2208: each release's converge journal lives beside the database on /data.
_RELEASE_JOURNAL_DIRECTORY: Final[str] = "vault-converge"


class _PassOutcome(Enum):
    """How one scheduled fleet pass ended, short of raising."""

    COMPLETED = "completed"
    # The provider refused the credential (#1866): skip repair, health fails.
    DEGRADED = "degraded"
    # A transient provider failure (#2195): skip repair, retry next interval.
    UNAVAILABLE = "unavailable"


class _HealthBinding:
    """Break the edge/supervisor construction cycle without a healthy default."""

    def __init__(self) -> None:
        self._lock = Lock()
        self._supervisor: PilotSupervisor | None = None

    def bind(self, supervisor: PilotSupervisor) -> None:
        """Bind exactly once before the public listener starts."""
        with self._lock:
            if self._supervisor is not None:
                raise RuntimeError("pilot health is already bound")
            self._supervisor = supervisor

    def __call__(self) -> bool:
        """Report unhealthy until all supervised components are alive."""
        with self._lock:
            supervisor = self._supervisor
        return supervisor is not None and supervisor.healthy


class _FleetFreshness:
    """Require a first completed report and reject a stale scheduler.

    With *availability*, a report is also stale once that many fleet passes
    in a row found the provider unavailable (#2195), however recent the last
    completed one.
    """

    def __init__(
        self,
        maximum_age_seconds: float,
        availability: Callable[[], bool] | None = None,
    ) -> None:
        self._maximum_age_seconds = maximum_age_seconds
        self._availability = availability
        self._lock = Lock()
        self._last_success: float | None = None

    def mark(self) -> None:
        """Record one clean or alert-only provider-authoritative report."""
        with self._lock:
            self._last_success = monotonic()

    def __call__(self) -> bool:
        """Return whether a report completed within the bounded cadence."""
        if self._availability is not None and not self._availability():
            return False
        with self._lock:
            observed = self._last_success
        return (
            observed is not None and monotonic() - observed <= self._maximum_age_seconds
        )


@dataclass(frozen=True, slots=True)
class PilotBundle:
    """One edge app, worker, router, scheduler, and their owned transports."""

    app: ASGIApp = field(repr=False)
    supervisor: PilotSupervisor = field(repr=False)
    worker: worker_cli.WorkerBundle = field(repr=False)
    router: routing_cli.ReplayRoutingBundle = field(repr=False)
    alerts: HttpFleetAlertSink = field(repr=False)
    relay: AlertRelay = field(repr=False)
    provider_auth: ProviderAuthState = field(repr=False)
    vault_alerts: HttpVaultAlertEndpoint | None = field(default=None, repr=False)
    provider_availability: ProviderAvailability | None = field(default=None, repr=False)
    fleet_pass_timing: FleetPassTiming | None = field(default=None, repr=False)

    def close(self) -> None:
        """Release provider, callback, and credential-state resources."""
        self.router.close()
        self.worker.close()
        self.alerts.close()
        if self.vault_alerts is not None:
            self.vault_alerts.close()


def build_parser() -> argparse.ArgumentParser:
    """Return the pilot's path-only secret and bounded policy contract."""
    parser = argparse.ArgumentParser(prog="creek-managed-vault-pilot")
    parser.add_argument("--database", type=Path, default=Path("/data/jobs.sqlite3"))
    parser.add_argument(
        "--consumer-tokens-file",
        type=Path,
        default=Path("/run/secrets/creek_control_tokens"),
    )
    parser.add_argument(
        "--fly-token-file",
        type=Path,
        default=Path("/run/secrets/creek_fly_token"),
    )
    parser.add_argument(
        "--fly-organization",
        default=os.environ.get("CREEK_PILOT_FLY_ORGANIZATION"),
    )
    parser.add_argument(
        "--fly-image",
        default=os.environ.get("CREEK_PILOT_VAULT_IMAGE"),
    )
    parser.add_argument(
        "--fly-token-expires-at",
        default=os.environ.get("CREEK_PILOT_FLY_TOKEN_EXPIRES_AT"),
    )
    # #1867: the token's non-secret ID and the expiry warning window, passed
    # through to every scheduled report.
    parser.add_argument(
        "--fly-token-id",
        default=os.environ.get("CREEK_PILOT_FLY_TOKEN_ID") or None,
    )
    parser.add_argument(
        "--fly-token-warning-hours",
        type=_positive_int,
        default=os.environ.get("CREEK_PILOT_FLY_TOKEN_WARNING_HOURS", "72"),
    )
    parser.add_argument("--fly-api-base-url", default="https://api.machines.dev")
    parser.add_argument(
        "--fly-region",
        default=os.environ.get("CREEK_PILOT_FLY_REGION", "iad"),
    )
    parser.add_argument("--fly-app-prefix", default="creek-vault")
    add_fly_machine_size_arguments(parser)
    parser.add_argument("--vault-port", type=_positive_int, default=8823)
    parser.add_argument(
        "--routing-readiness-timeout-seconds",
        type=_positive_int,
        default=20,
    )
    parser.add_argument("--provider-timeout-seconds", type=_positive_float, default=10)
    parser.add_argument("--request-timeout-seconds", type=_positive_float, default=20)
    parser.add_argument("--callback-timeout-seconds", type=_positive_float, default=5)
    parser.add_argument("--lease-seconds", type=_positive_float, default=30)
    parser.add_argument("--poll-interval-seconds", type=_positive_float, default=1)
    parser.add_argument(
        "--max-body-bytes",
        type=_positive_int,
        default=_REPLAY_BODY_CEILING,
    )
    parser.add_argument("--max-concurrency", type=_positive_int, default=32)
    parser.add_argument(
        "--secret-state-directory",
        type=Path,
        default=Path("/data/runtime-secrets"),
    )
    parser.add_argument(
        "--secret-master-key-file",
        type=Path,
        default=Path("/run/secrets/creek_secret_master_key"),
    )
    parser.add_argument(
        "--tls-ca-certificate-file",
        type=Path,
        default=Path("/run/secrets/creek_tls_ca_certificate"),
    )
    parser.add_argument(
        "--tls-ca-private-key-file",
        type=Path,
        default=Path("/run/secrets/creek_tls_ca_private_key"),
    )
    parser.add_argument(
        "--handoff-url",
        default=os.environ.get("CREEK_PILOT_HANDOFF_URL"),
    )
    parser.add_argument(
        "--handoff-token-file",
        type=Path,
        default=Path("/run/secrets/creek_handoff_token"),
    )
    parser.add_argument(
        "--alert-url",
        default=os.environ.get("CREEK_PILOT_ALERT_URL"),
    )
    parser.add_argument(
        "--fleet-policy-file",
        type=Path,
        default=Path("/run/secrets/creek_fleet_policy"),
    )
    parser.add_argument("--fleet-interval-seconds", type=_positive_float, default=300)
    parser.add_argument(
        "--reconcile-interval-seconds",
        type=_positive_float,
        default=os.environ.get("CREEK_PILOT_RECONCILE_INTERVAL_SECONDS"),
    )
    parser.add_argument(
        "--reconcile-interruption-window-seconds",
        type=_positive_float,
        default=os.environ.get("CREEK_PILOT_RECONCILE_WINDOW_SECONDS"),
    )
    parser.add_argument("--shutdown-timeout-seconds", type=_positive_float, default=180)
    parser.add_argument("--fly-app-name", default=os.environ.get("FLY_APP_NAME"))
    parser.add_argument("--fly-machine-id", default=os.environ.get("FLY_MACHINE_ID"))
    parser.add_argument("--fly-runtime-region", default=os.environ.get("FLY_REGION"))
    parser.add_argument("--fly-private-ip", default=os.environ.get("FLY_PRIVATE_IP"))
    parser.add_argument(
        "--expected-fly-app",
        default=os.environ.get("CREEK_PILOT_EXPECTED_APP"),
    )
    parser.add_argument("--host", default=_HOST, choices=(_HOST,))
    parser.add_argument("--port", type=int, default=_PORT, choices=(_PORT,))
    parser.add_argument(
        "--maximum-live-allocations",
        type=_release_bounded_allocations,
        default=_RELEASE_MAX_LIVE_ALLOCATIONS,
    )
    parser.add_argument("--disable-new-activations", action="store_true")
    # #2208: the scheduler converges stopped vault Machines after a release.
    # The control image names the release (Fly sets FLY_IMAGE_REF); the
    # switch stops automatic convergence during an incident.
    parser.add_argument(
        "--fly-control-image",
        default=os.environ.get("FLY_IMAGE_REF") or None,
    )
    parser.add_argument("--disable-release-converge", action="store_true")
    parser.add_argument(
        "--oauth-authorization-server",
        default=os.environ.get("CREEK_PILOT_OAUTH_AUTHORIZATION_SERVER"),
    )
    parser.add_argument(
        "--oauth-jwks-url",
        default=os.environ.get("CREEK_PILOT_OAUTH_JWKS_URL"),
    )
    worker_cli.add_mcp_oauth_roll_argument(parser)
    routing_cli.add_agent_token_status_arguments(parser)
    # One switch drives both halves: the worker mints each new allocation its
    # own resource (#2002) exactly when the edge routes it (#2003). Off by
    # default; enable only once Adepthood mints per-vault tokens (adepthood#3584).
    routing_cli.add_mcp_audience_arguments(parser)
    parser.set_defaults(
        routing_public_url=None,
        oauth_resource_url=None,
        private_tls_ca_certificate_file=None,
        tls_cert=None,
        tls_key=None,
        max_jobs=None,
    )
    return parser


def compose(args: argparse.Namespace, parser: argparse.ArgumentParser) -> PilotBundle:
    """Compose all mutable control boundaries over one SQLite/volume root."""
    required = {
        "--fly-organization": args.fly_organization,
        "--fly-image": args.fly_image,
        "--fly-token-expires-at": args.fly_token_expires_at,
        "--handoff-url": args.handoff_url,
        "--alert-url": args.alert_url,
        "FLY_APP_NAME": args.fly_app_name,
        "FLY_MACHINE_ID": args.fly_machine_id,
        "FLY_REGION": args.fly_runtime_region,
        "FLY_PRIVATE_IP": args.fly_private_ip,
        "CREEK_PILOT_EXPECTED_APP": args.expected_fly_app,
    }
    missing = [name for name, value in required.items() if not value]
    if missing:
        parser.error(f"{', '.join(missing)} required for the Fly pilot")
    if args.fly_app_name != args.expected_fly_app:
        parser.error("Fly app does not match the reviewed pilot app")
    validate_fly_runtime(
        args.fly_app_name,
        args.fly_machine_id,
        fly_region=args.fly_runtime_region,
        expected_region=args.fly_region,
        fly_private_ip=args.fly_private_ip,
    )
    expected_origin = f"https://{args.fly_app_name}.fly.dev"
    args.routing_public_url = expected_origin
    # The edge's MCP URL is what an agent's token is issued for (#1963), and
    # what every vault Machine names as its resource (#1974): one derivation.
    args.oauth_resource_url = mcp_resource_url(public_vault_url(expected_origin))
    if args.max_body_bytes != _REPLAY_BODY_CEILING:
        parser.error("--max-body-bytes must equal Fly replay's one MiB ceiling")
    if args.database.parent != args.secret_state_directory.parent:
        parser.error("database and encrypted runtime state must share one volume")
    reconcile_values = (
        args.reconcile_interval_seconds,
        args.reconcile_interruption_window_seconds,
    )
    if (reconcile_values[0] is None) != (reconcile_values[1] is None):
        parser.error(
            "reconcile interval and interruption window must be configured together"
        )
    if (
        reconcile_values[0] is not None
        and reconcile_values[1] is not None
        and reconcile_values[1] >= reconcile_values[0]
    ):
        parser.error("reconcile interruption window must be shorter than its cadence")
    # Owner decision R2-4: the alert relay closes this gate while fleet alerts
    # cannot be delivered, and the control plane refuses new activations.
    admission_gate = AdmissionGate()
    # #1866 extends R2-4 to a provider 401/403: while the provider refuses the
    # credential, new activations and worker claims stop and health fails.
    provider_auth = ProviderAuthState()
    # #2195: a transient provider failure in a fleet pass is retried, never
    # fatal; only a run of them fails health, and admission is untouched.
    provider_availability = ProviderAvailability()
    # #2207: a pass that overruns its fleet-scaled window is alerted and, after
    # a run of them, fails health; it never stops the scheduler.
    pass_store = ProvisioningStore(args.database)
    fleet_pass_timing = FleetPassTiming(
        lambda: pass_store.count_allocations(active_only=True),
        reconcile_window_seconds=args.reconcile_interruption_window_seconds,
    )
    activation_gate = _all_admit(admission_gate, provider_auth)
    control = control_cli.compose(args, parser, admission_gate=activation_gate)
    # #2019: reconcile resumes a failed create only through this same fence.
    admission = control_cli.admission_policy(args, activation_gate)
    worker: worker_cli.WorkerBundle | None = None
    router: routing_cli.ReplayRoutingBundle | None = None
    alerts: HttpFleetAlertSink | None = None
    vault_endpoint: HttpVaultAlertEndpoint | None = None
    try:
        worker = worker_cli.compose(args, parser, fly_replay_enabled=True)
        router = routing_cli.compose_replay(args, parser)
        alerts = HttpFleetAlertSink(args.alert_url, args.handoff_token_file)
        relay = AlertRelay(
            ProvisioningStore(args.database),
            admission_gate,
            alerts.deliver,
            backoff_seconds=args.fleet_interval_seconds,
        )
        # #2049: each report pass pulls running vaults' owed alerts into the
        # same relay, over the vaults' private 6PN listeners.
        vault_endpoint = HttpVaultAlertEndpoint()
        vault_alerts = _vault_alert_collector(args, vault_endpoint)
        if (
            args.shutdown_timeout_seconds >= _FLY_KILL_TIMEOUT_SECONDS
            or worker.minimum_claim_validity.total_seconds()
            >= args.shutdown_timeout_seconds
            or router.minimum_route_validity.total_seconds()
            >= args.shutdown_timeout_seconds
        ):
            parser.error("pilot shutdown budget does not fit Fly's kill timeout")
        health = _HealthBinding()
        worker_ready = Event()
        fleet_fresh = _FleetFreshness(
            args.fleet_interval_seconds * 2,
            _all_admit(provider_availability, fleet_pass_timing),
        )
        edge = build_edge_application(
            control,
            router.app,
            expected_host=f"{args.fly_app_name}.fly.dev",
            fly_app_name=args.fly_app_name,
            fly_machine_id=args.fly_machine_id,
            routing_miss_status=ROUTING_MISS_STATUS,
            healthy=health,
            per_allocation_mcp=args.per_allocation_mcp_resource,
        )
        server = uvicorn.Server(
            uvicorn.Config(
                edge,
                host=_HOST,
                port=_PORT,
                access_log=False,
                log_config=None,
                timeout_graceful_shutdown=args.shutdown_timeout_seconds - 1,
            )
        )
        supervisor = PilotSupervisor(
            (
                SupervisedComponent(
                    "edge",
                    lambda stop: _serve(server, stop),
                    ready=lambda: server.started,
                ),
                SupervisedComponent(
                    "worker",
                    lambda stop: _run_worker(
                        worker, args, stop, worker_ready, provider_auth
                    ),
                    ready=worker_ready.is_set,
                ),
                SupervisedComponent(
                    "scheduler",
                    lambda stop: _run_scheduler(
                        args,
                        stop,
                        fleet_fresh,
                        relay,
                        provider_auth,
                        admission=admission,
                        vaults=vault_alerts,
                        availability=provider_availability,
                        timing=fleet_pass_timing,
                        release=_deferred_release(args, worker),
                        secret_health=_DeferredSecretHealth(args),
                    ),
                    ready=_all_admit(fleet_fresh, provider_auth),
                ),
            )
        )
        health.bind(supervisor)
        return PilotBundle(
            edge,
            supervisor,
            worker,
            router,
            alerts,
            relay,
            provider_auth,
            vault_endpoint,
            provider_availability,
            fleet_pass_timing,
        )
    except BaseException:
        if vault_endpoint is not None:
            vault_endpoint.close()
        if alerts is not None:
            alerts.close()
        if router is not None:
            router.close()
        if worker is not None:
            worker.close()
        raise


def _vault_alert_collector(
    args: argparse.Namespace,
    endpoint: HttpVaultAlertEndpoint,
) -> VaultAlertCollector:
    """Compose the pull of owed vault alerts over the pilot's own records."""
    store = ProvisioningStore(args.database)
    records = DeferredSecretReader(
        functools.partial(
            ReadOnlyFlySecretManager,
            args.secret_state_directory,
            master_key_file=args.secret_master_key_file,
        )
    )
    return VaultAlertCollector(
        store,
        endpoint,
        FlyVaultAlertTargets(store, records, args.fly_app_prefix),
    )


class _DeferredSecretHealth:
    """Open the read-only secret records only when a deletion has failed (#1919).

    The worker already refuses a bad state directory or master key at start.
    One that stops opening later makes every record unreadable, so it is
    answered as exactly that and alerted, never raised: a housekeeping
    question must not stop the scheduler.
    """

    def __init__(self, args: argparse.Namespace) -> None:
        """Bind the parsed arguments; nothing is opened yet."""
        self._args = args

    def runtime_secret_is_unreadable(self, activation_id: str) -> bool:
        """Return whether *activation_id*'s stored record cannot be read."""
        try:
            records = ReadOnlyFlySecretManager(
                self._args.secret_state_directory,
                master_key_file=self._args.secret_master_key_file,
            )
        except ValueError:
            return True
        return records.runtime_secret_is_unreadable(activation_id)


class _DeferredRelease:
    """Compose the release converger on its first pass, not at composition.

    The pilot's worker and router validate the runtime-secret records at
    start; the converger opens its own read-only reader only once the
    scheduler runs its first pass (#2208).
    """

    def __init__(
        self, args: argparse.Namespace, worker: worker_cli.WorkerBundle
    ) -> None:
        """Bind the parsed arguments and the worker whose driver it reuses."""
        self._args = args
        self._worker = worker
        self._converger: release_converge.ReleaseConverger | None = None

    def __call__(self) -> None:
        """Run one release-converge pass, composing the converger first."""
        if self._converger is None:
            self._converger = _release_converger(self._args, self._worker.driver)
        self._converger()


def _deferred_release(
    args: argparse.Namespace, worker: worker_cli.WorkerBundle
) -> _DeferredRelease | None:
    """Return the scheduler's release step, or ``None`` when switched off."""
    if args.disable_release_converge:
        return None
    return _DeferredRelease(args, worker)


def _release_converger(
    args: argparse.Namespace,
    driver: FlyProviderDriver,
) -> release_converge.ReleaseConverger:
    """Compose the scheduler's release converger (#2208).

    It runs over the worker's driver bound to the read-only records the
    operator's ``--converge-vault-machines`` uses, so a pass can never issue,
    rotate or revoke a credential.

    Args:
        args: Parsed pilot arguments.
        driver: The worker's Fly driver.

    Returns:
        The converger of the release this process is running.
    """
    records = ReadOnlyFlySecretManager(
        args.secret_state_directory,
        master_key_file=args.secret_master_key_file,
    )
    reader = driver.with_secret_manager(records)
    key = release_converge.release_key(
        reader.policy_fingerprint(), args.fly_control_image
    )
    return release_converge.ReleaseConverger(
        ProvisioningStore(args.database),
        reader,
        release_converge.release_journal_path(
            args.database.parent / _RELEASE_JOURNAL_DIRECTORY, key
        ),
    )


def _all_admit(*probes: Callable[[], bool]) -> Callable[[], bool]:
    """Return one ``() -> bool`` probe that admits only while every probe does."""
    return lambda: all(probe() for probe in probes)


def _serve(server: uvicorn.Server, stop: Event) -> None:
    """Run the edge until another component or a process signal stops it."""
    watcher = Thread(
        target=_stop_server,
        args=(server, stop),
        name="creek-pilot-edge-stop",
        daemon=True,
    )
    watcher.start()
    server.run()


def _stop_server(server: uvicorn.Server, stop: Event) -> None:
    stop.wait()
    server.should_exit = True


def _run_worker(
    bundle: worker_cli.WorkerBundle,
    args: argparse.Namespace,
    stop: Event,
    ready: Event,
    admit_claims: Callable[[], bool] | None = None,
) -> None:
    """Run durable claims from the same SQLite file until coordinated stop."""
    ready.set()
    worker_cli.run_loop(
        bundle.worker,
        stop,
        poll_interval=timedelta(seconds=args.poll_interval_seconds),
        fly_token_expires_at=bundle.fly_token_expires_at,
        minimum_claim_validity=bundle.minimum_claim_validity,
        admit_claims=admit_claims,
    )


def _run_scheduler(
    args: argparse.Namespace,
    stop: Event,
    freshness: _FleetFreshness | None = None,
    alerts: AlertRelay | None = None,
    provider: ProviderAuthState | None = None,
    *,
    admission: ActivationAdmissionPolicy | None = None,
    vaults: VaultAlertCollector | None = None,
    availability: ProviderAvailability | None = None,
    timing: FleetPassTiming | None = None,
    release: Callable[[], None] | None = None,
    secret_health: RuntimeSecretHealth | None = None,
) -> None:
    """Serialize reports and optional repairs on explicit bounded cadences.

    A report the provider refused for its credential is not fresh: it skips
    the repair and leaves health failed, but the loop keeps running (#1866).
    A report that found the provider unavailable skips the repair the same
    way and is retried at the next interval; *availability* counts the run
    and alerts on entering it (#2195).
    Only the reconcile pass repairs, so only it receives *admission* (#2019).
    Only the report pass pulls owed vault alerts, so only it receives
    *vaults* (#2049).
    With *timing*, every pass is measured against its fleet-scaled window; an
    overrun is alerted and counted, never raised (#2207).
    With *release*, a completed report is followed by one release-converge
    pass (#2208), after freshness is marked so its bounded mutations never
    age the report health reads; a degraded or unavailable report skips it.
    With *secret_health*, a report names a failed deletion whose runtime-secret
    record cannot be read (#1919).
    """
    next_reconcile = (
        monotonic() + args.reconcile_interval_seconds
        if args.reconcile_interval_seconds is not None
        else None
    )
    while not stop.is_set():
        report = _timed(
            timing,
            "report",
            alerts,
            lambda: _run_fleet_pass(
                args,
                "report",
                alerts,
                provider,
                vaults=vaults,
                availability=availability,
                secret_health=secret_health,
            ),
        )
        if report is _PassOutcome.COMPLETED:
            next_reconcile = _reconcile_when_due(
                args,
                next_reconcile,
                alerts,
                provider,
                admission,
                availability=availability,
                timing=timing,
            )
            if freshness is not None:
                freshness.mark()
            if release is not None:
                release()
        stop.wait(args.fleet_interval_seconds)


def _reconcile_when_due(
    args: argparse.Namespace,
    next_reconcile: float | None,
    alerts: AlertRelay | None,
    provider: ProviderAuthState | None,
    admission: ActivationAdmissionPolicy | None = None,
    *,
    availability: ProviderAvailability | None = None,
    timing: FleetPassTiming | None = None,
) -> float | None:
    """Run one repair pass when its cadence is due; return the next due time.

    A repair that found the provider unavailable stays due, so it runs again
    after the next completed report rather than a whole cadence later (#2195).
    A repair that overran its window is alerted through *timing* and the
    cadence continues (#2207); before, it raised and stopped the pilot.
    """
    now = monotonic()
    if next_reconcile is None or now < next_reconcile:
        return next_reconcile
    outcome = _timed(
        timing,
        "reconcile",
        alerts,
        lambda: _run_fleet_pass(
            args, "reconcile", alerts, provider, admission, availability=availability
        ),
    )
    if outcome is _PassOutcome.UNAVAILABLE:
        return next_reconcile
    return float(now + args.reconcile_interval_seconds)


def _timed(
    timing: FleetPassTiming | None,
    command: str,
    alerts: AlertRelay | None,
    run_pass: Callable[[], _PassOutcome],
) -> _PassOutcome:
    """Run one pass, measured by *timing* when it is composed (#2207)."""
    if timing is None:
        return run_pass()
    collect = None if alerts is None else functools.partial(_alert_now, alerts)
    return timing.run(command, run_pass, collect)


def _alert_now(alerts: AlertRelay, kinds: tuple[str, ...]) -> None:
    """Hand *kinds* to the relay and deliver them now, not a pass later."""
    alerts.collect(kinds)
    alerts.flush()


def _run_fleet_pass(
    args: argparse.Namespace,
    command: str,
    alerts: AlertRelay | None,
    provider: ProviderAuthState | None = None,
    admission: ActivationAdmissionPolicy | None = None,
    *,
    vaults: VaultAlertCollector | None = None,
    availability: ProviderAvailability | None = None,
    secret_health: RuntimeSecretHealth | None = None,
) -> _PassOutcome:
    """Run one provider pass and hand its alerts to the retaining relay.

    The relay contains a failed delivery (R2-4): it retries with backoff and
    refuses new activations instead of stopping the scheduler, so the pass
    still counts as a completed provider-authoritative report.  A provider
    credential refusal degrades the same way when both the relay and the
    *provider* state are composed (#1866); without them it stays a scheduler
    failure.  A provider-unavailable exit (a timeout, ``429`` or ``5xx``)
    is contained the same way when the relay and *availability* are composed
    (#2195): counted, alerted on entry, and retried next interval.  Any other
    exit — a misconfiguration among them — still fails the scheduler.

    With *vaults*, a completed pass also pulls every running vault's owed
    alerts into the relay before its flush, and acknowledges them to the
    vaults only after it (#2049).
    With *secret_health*, the pass names a failed deletion whose secret record
    cannot be read (#1919).
    """
    run: Callable[..., int] = fleet_cli.main
    if admission is not None:
        run = functools.partial(run, admission=admission)
    if secret_health is not None:
        run = functools.partial(run, secret_health=secret_health)
    if alerts is None:
        exit_code = run(
            _fleet_arguments(args, command),
            emit_output=False,
        )
    else:
        exit_code = run(
            _fleet_arguments(args, command),
            emit_output=False,
            alert_sink=alerts.collect,
        )
        outcome = _record_provider_outcome(exit_code, alerts, provider, availability)
        observed = outcome is _PassOutcome.COMPLETED and exit_code in {
            _FLEET_CLEAN,
            _FLEET_ALERTS,
        }
        _flush(alerts, vaults if observed else None)
        if outcome is not _PassOutcome.COMPLETED:
            return outcome
    if exit_code == _FLEET_ALERTS and alerts is None:
        raise RuntimeError("scheduled fleet alerts had no delivery transport")
    if exit_code not in {_FLEET_CLEAN, _FLEET_ALERTS}:
        raise RuntimeError(f"scheduled fleet {command} was not clean")
    return _PassOutcome.COMPLETED


def _flush(alerts: AlertRelay, vaults: VaultAlertCollector | None) -> None:
    """Pull owed vault alerts into *alerts*, flush, then acknowledge them.

    The order is the delivery guarantee: a vault stops owing an alert only
    after the relay has delivered it or durably retained it for retry.
    """
    if vaults is not None:
        vaults.collect(alerts.collect)
    alerts.flush()
    if vaults is not None:
        vaults.commit()


def _record_provider_outcome(
    exit_code: int,
    alerts: AlertRelay,
    provider: ProviderAuthState | None,
    availability: ProviderAvailability | None,
) -> _PassOutcome:
    """Update the provider states from one pass; return how it ended.

    ``COMPLETED`` here means only "neither degraded nor unavailable": the
    caller still fails any exit that is not clean.
    """
    if _record_provider_auth(exit_code, alerts, provider):
        return _PassOutcome.DEGRADED
    if availability is None:
        return _PassOutcome.COMPLETED
    if exit_code == _FLEET_PROVIDER_UNAVAILABLE:
        availability.record_unavailable(alerts.collect)
        return _PassOutcome.UNAVAILABLE
    if exit_code in {_FLEET_CLEAN, _FLEET_ALERTS}:
        availability.record_available()
    return _PassOutcome.COMPLETED


def _record_provider_auth(
    exit_code: int,
    alerts: AlertRelay,
    provider: ProviderAuthState | None,
) -> bool:
    """Update *provider* from one pass; return whether the pass degraded."""
    if provider is None:
        return False
    if exit_code == _FLEET_PROVIDER_AUTH_FAILED:
        provider.record_failure(alerts.collect)
        return True
    if exit_code in {_FLEET_CLEAN, _FLEET_ALERTS}:
        provider.record_success()
    return False


def _fleet_arguments(args: argparse.Namespace, command: str = "report") -> list[str]:
    return [
        command,
        "--database",
        str(args.database),
        "--fly-token-file",
        str(args.fly_token_file),
        "--fly-organization",
        args.fly_organization,
        "--fly-image",
        args.fly_image,
        "--fly-api-base-url",
        args.fly_api_base_url,
        "--fly-token-expires-at",
        args.fly_token_expires_at,
        "--policy-file",
        str(args.fleet_policy_file),
        "--fly-token-warning-hours",
        str(args.fly_token_warning_hours),
        # #2195: the fleet pass's Fly calls are bounded by the router's flag.
        "--provider-timeout-seconds",
        str(args.provider_timeout_seconds),
        *(() if args.fly_token_id is None else ("--fly-token-id", args.fly_token_id)),
    ]


def main(argv: Sequence[str] | None = None) -> None:
    """Run one fail-closed pilot process until signal or component failure."""
    logging.basicConfig(level=logging.INFO)
    parser = build_parser()
    args = parser.parse_args(argv)
    one_shot = worker_cli.selects_one_shot(args, parser)
    bundle = compose(args, parser)
    if one_shot:
        try:
            status = worker_cli.run_one_shot(
                args, bundle.worker.driver, bundle.worker.secrets
            )
        finally:
            bundle.close()
        raise SystemExit(status)

    def request_stop(signum: int, frame: object) -> None:
        del signum, frame
        bundle.supervisor.request_stop()

    prior_term = signal.signal(signal.SIGTERM, request_stop)
    prior_interrupt = signal.signal(signal.SIGINT, request_stop)
    try:
        bundle.supervisor.start()
        bundle.supervisor.wait_for_stop()
        bundle.supervisor.stop(timeout=args.shutdown_timeout_seconds)
    finally:
        bundle.close()
        signal.signal(signal.SIGTERM, prior_term)
        signal.signal(signal.SIGINT, prior_interrupt)
    if bundle.supervisor.failed:
        raise SystemExit(1)
    _LOGGER.info("managed vault pilot stopped")


def _positive_int(value: str) -> int:
    parsed = int(value)
    if parsed <= 0:
        raise argparse.ArgumentTypeError("must be greater than zero")
    return parsed


def _release_bounded_allocations(value: str) -> int:
    """Parse a live-allocation cap between one and the release cap inclusive."""
    parsed = _positive_int(value)
    if parsed > _RELEASE_MAX_LIVE_ALLOCATIONS:
        raise argparse.ArgumentTypeError(
            f"must not exceed the release cap of {_RELEASE_MAX_LIVE_ALLOCATIONS}"
        )
    return parsed


def _positive_float(value: str) -> float:
    parsed = float(value)
    if not math.isfinite(parsed) or parsed <= 0:
        raise argparse.ArgumentTypeError("must be finite and greater than zero")
    return parsed


if __name__ == "__main__":
    main()
