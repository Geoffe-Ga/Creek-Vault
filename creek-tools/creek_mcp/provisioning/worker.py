"""Lease-driven provisioning worker that performs no work in API requests (#1768)."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from creek_mcp.provisioning.driver import (
    HandoffError,
    OneTimeCredentialHandoff,
    ProviderDriver,
    ProviderError,
)
from creek_mcp.provisioning.models import CustodyMode, FailureReason, JobOperation
from creek_mcp.provisioning.store import LostJobLeaseError

if TYPE_CHECKING:
    from creek_mcp.provisioning.store import ProvisioningStore

_LOGGER = logging.getLogger(__name__)


class ProvisioningWorker:
    """Claim and settle at most one durable provider operation per invocation."""

    def __init__(
        self,
        store: ProvisioningStore,
        driver: ProviderDriver,
        handoff: OneTimeCredentialHandoff,
        *,
        lease_for: timedelta = timedelta(minutes=1),
    ) -> None:
        """Bind the durable queue to injected provider and handoff adapters."""
        self._store = store
        self._driver = driver
        self._handoff = handoff
        self._lease_for = lease_for

    def run_once(self, *, now: datetime | None = None) -> bool:
        """Process one claim and return whether work was available."""
        self._store.expire_key_ceremonies(now=now)
        claimed = self._store.claim_next(now=now, lease_for=self._lease_for)
        if claimed is None:
            return False
        try:
            if claimed.job.operation is JobOperation.DELETE:
                outcome = self._driver.delete(
                    claimed.job,
                    claimed.provider_allocation_id,
                )
                self._store.complete_delete(
                    claimed.job.job_id,
                    claimed.lease_token,
                    outcome,
                    now=now,
                )
            else:
                allocation = self._driver.provision(claimed.job)

                def handoff() -> None:
                    self._handoff.deliver(
                        claimed.job.job_id,
                        claimed.job.consumer_identity,
                        allocation.vault_url,
                        allocation.consumer_credential,
                    )

                self._store.complete_create(
                    claimed.job.job_id,
                    claimed.lease_token,
                    allocation.allocation_id,
                    handoff=handoff,
                    custody_mode=CustodyMode.PROVIDER_MANAGED,
                    now=now,
                )
        except ProviderError as failure:
            self._record_failure(
                claimed.job.job_id,
                claimed.lease_token,
                failure.reason,
                retryable=failure.retryable,
                now=now,
            )
        except HandoffError as failure:
            self._record_failure(
                claimed.job.job_id,
                claimed.lease_token,
                FailureReason.HANDOFF_FAILED,
                retryable=failure.retryable,
                now=now,
            )
        except LostJobLeaseError:
            _LOGGER.info(
                "provisioning result discarded after lease loss job_id=%s",
                claimed.job.job_id,
            )
        except Exception as exc:
            # The record says only ``internal_error``, so without the type name
            # a fault of Creek's own can't be told from any other. The message
            # stays out: a provider's may quote a credential (#1406).
            _LOGGER.error(
                "provisioning job hit an unexpected %s job_id=%s",
                type(exc).__name__,
                claimed.job.job_id,
            )
            self._record_failure(
                claimed.job.job_id,
                claimed.lease_token,
                FailureReason.INTERNAL_ERROR,
                retryable=True,
                now=now,
            )
        return True

    def _record_failure(
        self,
        job_id: str,
        lease_token: str,
        reason: FailureReason,
        *,
        retryable: bool,
        now: datetime | None,
    ) -> None:
        """Persist and log only the stable, content-free failure classification."""
        try:
            self._store.record_failure(
                job_id,
                lease_token,
                reason,
                retryable=retryable,
                now=now,
            )
        except LostJobLeaseError:
            _LOGGER.info(
                "provisioning failure discarded after lease loss job_id=%s reason=%s",
                job_id,
                reason.value,
            )
            return
        _LOGGER.info(
            "provisioning job failed job_id=%s reason=%s retryable=%s",
            job_id,
            reason.value,
            retryable,
        )
