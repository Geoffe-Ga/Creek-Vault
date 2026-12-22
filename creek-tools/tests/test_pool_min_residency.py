"""``pool_min_below_one``: the pool's declared warm minimum (#1931, T19).

ADR-0016's T19 asks the fleet report to raise ``pool_min_below_one`` when the
pool's minimum residency falls below one, which turns a warm pool into a cold
one.  Under O5 residency is the vendor's property and no provider API reports
it, so the figure is an operator declaration in the policy file's ``[usage]``
table.  Everything here is hermetic: nothing dials a vendor or bills.
"""

from __future__ import annotations

import dataclasses
import json
import re
from typing import TYPE_CHECKING

import pytest

from creek_mcp.provisioning.budget import (
    Alert,
    AlertKind,
    InjectedUsage,
    load_policy_file,
)
from creek_mcp.provisioning.driver import FakeProviderDriver
from creek_mcp.provisioning.reconcile import FleetReconciler, FleetReport
from creek_mcp.provisioning.store import ProvisioningStore
from tests.test_provisioning_credential_expiry import _POLICY_TOML
from tests.test_provisioning_reconcile import _NOW, _policy

if TYPE_CHECKING:
    from pathlib import Path


def _report(tmp_path: Path, minimum: int | None) -> FleetReport:
    """Run one report over an empty fleet that declares *minimum*."""
    driver = FakeProviderDriver()
    usage = InjectedUsage(None, None, None, pool_min_residency=minimum)
    store = ProvisioningStore(tmp_path / "provisioning.sqlite3")
    return FleetReconciler(store, driver, driver, _policy(), usage=usage).run_once(
        now=_NOW, repair=False
    )


def test_a_minimum_of_zero_alerts_on_the_fleet(tmp_path: Path) -> None:
    """Below one the pool may be cold, and exactly one alert says so."""
    report = _report(tmp_path, 0)

    assert report.alerts == (
        Alert(AlertKind.POOL_MIN_BELOW_ONE, "fleet", None, "0", "1"),
    )
    assert report.telemetry.pool_min_residency == 0
    assert report.telemetry.sources["pool_min_residency"] == "injected"


@pytest.mark.parametrize("minimum", [1, 2])
def test_a_minimum_of_one_or_more_does_not_alert(tmp_path: Path, minimum: int) -> None:
    """One is the boundary: it is warm by declaration, so it is quiet."""
    assert _report(tmp_path, minimum).alerts == ()


def test_an_undeclared_minimum_is_unavailable_and_quiet(tmp_path: Path) -> None:
    """Nothing declared is reported as unavailable, never read as zero."""
    report = _report(tmp_path, None)

    assert report.alerts == ()
    assert report.telemetry.pool_min_residency is None
    assert report.telemetry.sources["pool_min_residency"] == "unavailable"


def test_the_alert_row_is_content_free(tmp_path: Path) -> None:
    """Closed codes and counts only: no hostname, URL or free text."""
    (alert,) = _report(tmp_path, 0).alerts

    row = dataclasses.asdict(alert)

    assert row == {
        "kind": "pool_min_below_one",
        "subject": "fleet",
        "age_seconds": None,
        "measured": "0",
        "threshold": "1",
    }
    rendered = json.dumps(row)
    assert "://" not in rendered
    assert re.search(r"\w\.\w", rendered) is None


def test_the_kind_is_its_own() -> None:
    """Neither a leftover key nor a Machine that never stops (#1931)."""
    assert AlertKind.POOL_MIN_BELOW_ONE.value == "pool_min_below_one"
    assert AlertKind.POOL_MIN_BELOW_ONE not in {
        AlertKind.POOL_CREDENTIAL_ORPHAN,
        AlertKind.CONTINUOUS_RUNNING,
    }


@pytest.mark.parametrize(
    ("body", "expected"),
    [("", None), ("[usage]\npool_min_residency = 0\n", 0)],
)
def test_the_policy_file_carries_the_minimum(
    tmp_path: Path, body: str, expected: int | None
) -> None:
    """The operator's ``[usage]`` table is the one place it comes from."""
    path = tmp_path / "policy.toml"
    path.write_text(_POLICY_TOML + body, encoding="utf-8")

    loaded = load_policy_file(path, today=_NOW.date())

    assert loaded.usage.pool_min_residency == expected


def test_a_negative_minimum_is_refused_by_name(tmp_path: Path) -> None:
    """A figure no pool can have is an operator error, not an alert."""
    path = tmp_path / "policy.toml"
    path.write_text(
        f"{_POLICY_TOML}[usage]\npool_min_residency = -1\n", encoding="utf-8"
    )

    with pytest.raises(ValueError, match="pool_min_residency must not be negative"):
        load_policy_file(path, today=_NOW.date())
