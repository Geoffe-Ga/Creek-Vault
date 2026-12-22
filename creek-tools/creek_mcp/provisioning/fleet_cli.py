"""Operator fleet CLI: reconciliation report, repair, and emergency stop (#1769).

``creek-provisioning-fleet`` is a separate process from the API and worker.
It holds a Fly driver whose secret manager refuses to issue or revoke, so it
can inventory and stop Machines but can never provision or delete.  Every
rate, budget, duration and review threshold comes from ``--policy-file``.
Production Fly inventory discovers the configured organization directly;
``--inventory-file`` remains an additive audit input.

Exit codes: 0 clean, 3 alerts present, 1 provider unavailable (or any
emergency-stop failure), 2 usage error, 4 the provider refused the credential
(a ``401``/``403``; #1866).
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import logging
import math
import re
import sys
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Final

import httpx

from creek_mcp.provisioning.budget import estimate_monthly_cost, load_policy_file
from creek_mcp.provisioning.credential_expiry import (
    PROVIDER_CREDENTIAL_WARN_WITHIN,
    check_provider_credential,
    parse_declared_expiry,
    validate_token_id,
)
from creek_mcp.provisioning.driver import ProviderError
from creek_mcp.provisioning.fleet_schema import month_range
from creek_mcp.provisioning.fly import (
    FlyCredential,
    FlyCredentialScope,
    FlyProviderDriver,
    FlyProviderPolicy,
    RefusingSecretManager,
)
from creek_mcp.provisioning.reconcile import (
    FleetReconciler,
    ProviderAuthenticationError,
    ReconcileUnavailableError,
)
from creek_mcp.provisioning.store import ProvisioningStore
from creek_mcp.provisioning.vault_alert_schema import CollectionOutcome

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from creek_mcp.provisioning.budget import Alert, PolicyFile
    from creek_mcp.provisioning.inventory import FleetInventorySource, FleetStopper
    from creek_mcp.provisioning.models import FleetJob, FleetTelemetry
    from creek_mcp.provisioning.reconcile import RuntimeSecretHealth
    from creek_mcp.provisioning.store import ActivationAdmissionPolicy

_LOGGER = logging.getLogger(__name__)
_DEFAULT_API_BASE_URL: Final[str] = "https://api.machines.dev"
_EXIT_CLEAN: Final[int] = 0
# Public: the supervised pilot retries on this code instead of exiting (#2195).
EXIT_PROVIDER_UNAVAILABLE: Final[int] = 1
_EXIT_UNAVAILABLE: Final[int] = EXIT_PROVIDER_UNAVAILABLE
# The same bound the replay router's provider calls default to: no fleet call
# waits on Fly for longer, so a hung request cannot hold the scheduler (#2195).
_DEFAULT_PROVIDER_TIMEOUT_SECONDS: Final[float] = 10.0
_EXIT_ALERTS: Final[int] = 3
# Public: the supervised pilot degrades on this code instead of exiting (#1866).
EXIT_PROVIDER_AUTH_FAILED: Final[int] = 4
_REPORT_COMMANDS: Final[frozenset[str]] = frozenset({"report", "reconcile"})
_INVENTORY_ERROR: Final[str] = (
    "--inventory-file must be a JSON list of app names ([a-z0-9-]) "
    "or objects with such a name"
)
_APP_NAME_RE: Final[re.Pattern[str]] = re.compile(r"[a-z0-9-]+")
_MONTH_RE: Final[re.Pattern[str]] = re.compile(r"\d{4}-(0[1-9]|1[0-2])")
# Owner decision R2-2: org tokens live at most 90 days; the scheduled report
# warns 72 hours before the recorded expiry (#1867, #1868).
_MAX_FLY_TOKEN_LIFETIME: Final[timedelta] = timedelta(days=90)
_SECONDS_PER_HOUR: Final[int] = 3600


@dataclass(frozen=True, slots=True)
class FleetDriverBundle:
    """The two narrow provider seams a fleet command may hold."""

    inventory: FleetInventorySource
    stopper: FleetStopper
    _close: Callable[[], None] = field(default=lambda: None, repr=False)

    def close(self) -> None:
        """Release the provider transport owned by this fleet pass."""
        self._close()


def build_parser() -> argparse.ArgumentParser:
    """Return the fleet CLI's non-secret command-line contract."""
    parser = argparse.ArgumentParser(
        prog="creek-provisioning-fleet",
        description=(
            "Reconcile the provisioning fleet against the provider, report "
            "telemetry and budget alerts, or stop every live Machine."
        ),
    )
    commands = parser.add_subparsers(dest="command", required=True)
    for name, description in (
        ("report", "Observe and report; never repairs provider state."),
        ("reconcile", "Report and perform the two bounded repairs."),
        ("emergency-stop", "Stop every live Machine; destroys nothing."),
    ):
        command = commands.add_parser(name, help=description)
        _add_common_arguments(command)
        if name in _REPORT_COMMANDS:
            _add_report_arguments(command)
    return parser


def _add_common_arguments(command: argparse.ArgumentParser) -> None:
    """Add the store and provider arguments every command needs."""
    command.add_argument("--database", type=Path, required=True)
    command.add_argument("--fly-token-file", type=Path)
    command.add_argument("--fly-organization")
    command.add_argument("--fly-image")
    command.add_argument("--fly-api-base-url", default=_DEFAULT_API_BASE_URL)
    command.add_argument("--fly-token-expires-at")
    command.add_argument(
        "--provider-timeout-seconds",
        type=_positive_seconds,
        default=_DEFAULT_PROVIDER_TIMEOUT_SECONDS,
    )


def _add_report_arguments(command: argparse.ArgumentParser) -> None:
    """Add the policy, inventory and recording arguments of report/reconcile."""
    command.add_argument("--policy-file", type=Path, required=True)
    command.add_argument("--inventory-file", type=Path)
    command.add_argument("--record-month", metavar="YYYY-MM")
    command.add_argument("--confidential-compute-changed", action="store_true")
    # #1867: the non-secret ID of the Fly token, and how far ahead of its
    # recorded expiry the report starts raising provider_credential_expiring.
    command.add_argument("--fly-token-id")
    command.add_argument(
        "--fly-token-warning-hours",
        type=_positive_hours,
        default=int(PROVIDER_CREDENTIAL_WARN_WITHIN.total_seconds())
        // _SECONDS_PER_HOUR,
    )


def _positive_hours(value: str) -> int:
    """Parse a whole number of hours greater than zero."""
    parsed = int(value)
    if parsed <= 0:
        raise argparse.ArgumentTypeError("must be greater than zero")
    return parsed


def _positive_seconds(value: str) -> float:
    """Parse a finite number of seconds greater than zero."""
    parsed = float(value)
    if not math.isfinite(parsed) or parsed <= 0:
        raise argparse.ArgumentTypeError("must be a finite number above zero")
    return parsed


def _utc_now() -> datetime:
    """Return the wall clock the CLI observes with unless a test injects one."""
    return datetime.now(tz=UTC)


def compose_fly(
    args: argparse.Namespace,
    parser: argparse.ArgumentParser,
    *,
    clock: Callable[[], datetime] | None = None,
    transport: httpx.BaseTransport | None = None,
) -> FleetDriverBundle:
    """Build the Fly driver from mounted, non-secret arguments plus a token file."""
    required = (
        ("--fly-token-file", args.fly_token_file),
        ("--fly-organization", args.fly_organization),
        ("--fly-image", args.fly_image),
        ("--fly-token-expires-at", args.fly_token_expires_at),
    )
    missing = [flag for flag, value in required if value is None]
    if missing:
        parser.error(f"{', '.join(missing)} required for the Fly provider")
    try:
        expires_at = datetime.fromisoformat(args.fly_token_expires_at)
    except ValueError:
        parser.error("--fly-token-expires-at must be an ISO-8601 timestamp")
    if expires_at.tzinfo is None:
        parser.error("--fly-token-expires-at must carry a timezone")
    observed_at = (clock or _utc_now)()
    if expires_at <= observed_at:
        parser.error("--fly-token-expires-at must be in the future")
    if expires_at > observed_at + _MAX_FLY_TOKEN_LIFETIME:
        parser.error("--fly-token-expires-at must be no more than 90 days away")
    try:
        credential = FlyCredential.from_file(
            args.fly_token_file,
            organization=args.fly_organization,
            scope=FlyCredentialScope.ORG_DEPLOY,
            expires_at=expires_at,
        )
        policy = FlyProviderPolicy(
            organization=args.fly_organization,
            image=args.fly_image,
            api_base_url=args.fly_api_base_url,
            discover_organization_apps=True,
        )
    except ValueError as exc:
        parser.error(f"--fly-token-file or Fly policy is invalid: {exc}")
    client = httpx.Client(
        base_url=policy.api_base_url,
        timeout=httpx.Timeout(args.provider_timeout_seconds),
        transport=transport,
    )
    driver = FlyProviderDriver(policy, credential, RefusingSecretManager(), client)
    return FleetDriverBundle(
        inventory=driver,
        stopper=driver,
        _close=client.close,
    )


def _load_policy(
    path: Path,
    parser: argparse.ArgumentParser,
    *,
    now: datetime,
) -> PolicyFile:
    """Load the operator policy or exit 2 naming the offending key only.

    *now* dates the pool price sheet, so an undated or stale pool rate is
    refused here rather than silently pricing the fleet report (T16).
    """
    try:
        policy_file = load_policy_file(path, today=now.astimezone(UTC).date())
    except ValueError as exc:
        parser.error(f"--policy-file is invalid: {exc}")
    return policy_file


def _load_inventory_names(
    path: Path | None,
    parser: argparse.ArgumentParser,
) -> tuple[str, ...]:
    """Read the injected app-name list (``fly apps list --json`` or plain strings)."""
    if path is None:
        return ()
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        parser.error("--inventory-file is unreadable or not JSON")
    if not isinstance(document, list):
        parser.error(_INVENTORY_ERROR)
    names: list[str] = []
    for item in document:
        name = item.get("name", item.get("Name")) if isinstance(item, dict) else item
        if not isinstance(name, str) or _APP_NAME_RE.fullmatch(name) is None:
            parser.error(_INVENTORY_ERROR)
        names.append(name)
    return tuple(names)


def _record_month_target(
    args: argparse.Namespace,
    parser: argparse.ArgumentParser,
    now: datetime,
) -> str | None:
    """Validate ``--record-month``: a ``YYYY-MM`` month that has already ended."""
    month: str | None = args.record_month
    if month is None:
        return None
    if _MONTH_RE.fullmatch(month) is None:
        parser.error("--record-month must be a calendar month written as YYYY-MM")
    _, month_end = month_range(month)
    if month_end > now:
        parser.error("--record-month must name a month that has already ended")
    return month


def main(
    argv: Sequence[str] | None = None,
    *,
    compose: Callable[
        [argparse.Namespace, argparse.ArgumentParser], FleetDriverBundle
    ] = compose_fly,
    clock: Callable[[], datetime] | None = None,
    emit_output: bool = True,
    alert_sink: Callable[[tuple[str, ...]], None] | None = None,
    admission: ActivationAdmissionPolicy | None = None,
    secret_health: RuntimeSecretHealth | None = None,
) -> int:
    """Run one fleet command; the supervised pilot suppresses private output.

    *admission* is the control plane's create fence.  ``reconcile`` resumes a
    recoverable failed create only through it, so without one (the standalone
    operator CLI) such a create is reported but never resumed (#2019).
    *secret_health* names a failed deletion's unreadable secret record
    (#1919); this CLI mounts no secret state, so only the pilot passes one.
    """
    parser = build_parser()
    args = parser.parse_args(argv)
    store = ProvisioningStore(args.database)
    if args.command == "emergency-stop":
        bundle = compose(args, parser)
        try:
            return _run_emergency_stop(store, bundle.stopper)
        finally:
            bundle.close()
    now = (clock or _utc_now)()
    policy_file = _load_policy(args.policy_file, parser, now=now)
    app_names = _load_inventory_names(args.inventory_file, parser)
    month = _record_month_target(args, parser, now)
    credential_alert = _provider_credential_alert(
        args, parser, now=now, alert_sink=alert_sink
    )
    bundle = compose(args, parser)
    try:
        return _run_report(
            args,
            store,
            bundle,
            policy_file,
            app_names,
            now=now,
            month=month,
            emit_output=emit_output,
            alert_sink=alert_sink,
            admission=admission,
            secret_health=secret_health,
            extra_alerts=() if credential_alert is None else (credential_alert,),
        )
    finally:
        bundle.close()


def _provider_credential_alert(
    args: argparse.Namespace,
    parser: argparse.ArgumentParser,
    *,
    now: datetime,
    alert_sink: Callable[[tuple[str, ...]], None] | None,
) -> Alert | None:
    """Judge the recorded Fly token expiry before any provider call (#1867).

    Only a pass that holds a Fly token has a provider credential to date.  An
    expired or unrecorded expiry is announced first and then refused, so the
    operator hears about it before the report stops; a merely expiring one is
    returned for the report to carry beside the reconciler's alerts.  Nothing
    here opens the token file, and no refusal repeats a configured value.
    """
    if args.fly_token_file is None:
        return None
    try:
        token_id = (
            None if args.fly_token_id is None else validate_token_id(args.fly_token_id)
        )
    except ValueError:
        parser.error("--fly-token-id must be a short non-secret token ID")
    try:
        expires_at = parse_declared_expiry(args.fly_token_expires_at)
    except ValueError:
        parser.error("--fly-token-expires-at must be a timezone-aware ISO-8601 instant")
    check = check_provider_credential(
        token_id,
        expires_at,
        now=now,
        warn_within=timedelta(hours=args.fly_token_warning_hours),
    )
    alert = check.alert()
    if alert is not None:
        _LOGGER.warning("provider credential alert: %s", alert.measured)
    if check.refused:
        if alert_sink is not None and alert is not None:
            alert_sink((alert.kind.value,))
        parser.error("--fly-token-expires-at has passed or was never recorded")
    return alert


def _run_report(
    args: argparse.Namespace,
    store: ProvisioningStore,
    bundle: FleetDriverBundle,
    policy_file: PolicyFile,
    app_names: tuple[str, ...],
    *,
    now: datetime,
    month: str | None,
    emit_output: bool,
    alert_sink: Callable[[tuple[str, ...]], None] | None,
    admission: ActivationAdmissionPolicy | None,
    secret_health: RuntimeSecretHealth | None = None,
    extra_alerts: tuple[Alert, ...] = (),
) -> int:
    """Run one pass, optionally emitting the private operator report."""
    reconciler = FleetReconciler(
        store,
        bundle.inventory,
        bundle.stopper,
        policy_file.policy,
        extra_app_names=app_names,
        usage=policy_file.usage,
        admission=admission,
        secret_health=secret_health,
    )
    try:
        report = reconciler.run_once(
            now=now,
            repair=args.command == "reconcile",
            confidential_compute_changed=args.confidential_compute_changed,
        )
    except ProviderAuthenticationError:
        if emit_output:
            print(
                json.dumps({"error": "provider_authentication_failed"}),
                file=sys.stderr,
            )
        return EXIT_PROVIDER_AUTH_FAILED
    except ReconcileUnavailableError:
        if emit_output:
            print(json.dumps({"error": "provider_unavailable"}), file=sys.stderr)
        return EXIT_PROVIDER_UNAVAILABLE
    if extra_alerts:
        report = dataclasses.replace(report, alerts=(*report.alerts, *extra_alerts))
    if month is not None:
        _record_closed_month(store, report.telemetry, policy_file, month, now)
    for alert in report.alerts:
        if emit_output:
            _LOGGER.warning(
                "fleet alert kind=%s subject=%s", alert.kind.value, alert.subject
            )
        else:
            _LOGGER.warning("fleet alert kind=%s", alert.kind.value)
    if report.alerts and alert_sink is not None:
        alert_sink(tuple(alert.kind.value for alert in report.alerts))
    if emit_output:
        document = report.to_dict()
        document["vault_alerts_owed"] = _vault_alerts_owed(store)
        print(json.dumps(document, indent=2, sort_keys=True))
    return _EXIT_ALERTS if report.alerts else _EXIT_CLEAN


def _vault_alerts_owed(store: ProvisioningStore) -> list[dict[str, object]]:
    """Return every vault still owing alerts, or last not read (#2049).

    The control plane cannot read a stopped vault's volume, so this is what
    the pilot's own pulls last saw: closed alert-kind counts per allocation,
    kept from the last successful read while the vault was unreachable.
    """
    return [
        status.to_dict()
        for status in store.vault_alert_status()
        if status.owed or status.outcome is not CollectionOutcome.COLLECTED
    ]


def _record_closed_month(
    store: ProvisioningStore,
    telemetry: FleetTelemetry,
    policy_file: PolicyFile,
    month: str,
    now: datetime,
) -> None:
    """Record *month* from its own stored running buckets plus injected usage.

    Storage components come from the current inventory; compute comes from the
    month's sampled seconds unless ``[usage]`` injected the invoice figure.
    """
    running = store.running_seconds_by_allocation(month)
    closed = dataclasses.replace(
        telemetry,
        running_machine_seconds_by_allocation=running,
        running_machine_seconds_fleet=sum(running.values()),
    )
    estimate = estimate_monthly_cost(closed, policy_file.policy, now=now, month=month)
    store.record_budget_month(
        month,
        estimate.estimated_month,
        policy_file.policy.monthly_budget,
        policy_file.policy.currency,
        now=now,
    )


def _has_live_allocation(entry: FleetJob) -> bool:
    """Return whether *entry* still owns a provider allocation."""
    return (
        entry.provider_allocation_id is not None and entry.allocation_deleted_at is None
    )


def _run_emergency_stop(store: ProvisioningStore, stopper: FleetStopper) -> int:
    """Stop every allocation's Machine, continue past failures, destroy nothing."""
    outcomes: list[dict[str, str | None]] = []
    failed = 0
    for entry in filter(_has_live_allocation, store.list_fleet_jobs()):
        try:
            stopper.stop(entry.job.activation_id)
            outcome = "ok"
        except ProviderError as exc:
            failed += 1
            outcome = f"failed:{exc.reason.value}"
        outcomes.append(
            {
                "job_id": entry.job.job_id,
                "provider_allocation_id": entry.provider_allocation_id,
                "outcome": outcome,
            }
        )
    document = {
        "stopped": len(outcomes) - failed,
        "failed": failed,
        "outcomes": outcomes,
    }
    print(json.dumps(document, indent=2, sort_keys=True))
    return _EXIT_UNAVAILABLE if failed else _EXIT_CLEAN


if __name__ == "__main__":
    sys.exit(main())
