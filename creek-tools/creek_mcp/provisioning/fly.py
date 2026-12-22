"""Reconcile-first Fly Machines provider driver for issue #1770.

The adapter deliberately speaks the documented HTTP API instead of shelling
out to ``flyctl``.  Provider and runtime credentials are injected through
repr-safe values, while durable identity comes only from activation metadata.
That separation lets a retry recover resources created before the control
plane managed to persist the provider result.
"""

from __future__ import annotations

import base64
import dataclasses
import hashlib
import ipaddress
import json
import os
import re
import stat
from dataclasses import dataclass, field
from enum import StrEnum, unique
from typing import TYPE_CHECKING, Any, Final, Never, Protocol, cast
from urllib.parse import urlencode

import httpx

from creek.classify.llm.consent import MANAGED_VAULT_ENV
from creek_mcp.provisioning.driver import ProviderAllocation, ProviderError
from creek_mcp.provisioning.inventory import ProviderResource
from creek_mcp.provisioning.models import (
    DeletionOutcome,
    FailureReason,
    McpOAuthSettings,
    ResourceClass,
    ResourceState,
    RoutableAllocation,
    public_vault_url,
)
from creek_mcp.provisioning.pool_bundle import (
    PoolCredentialInventory,
    PoolRuntimeBundle,
    pool_machine_files,
    pool_runtime_env,
)
from creek_mcp.provisioning.replay_contract import is_replay_state
from creek_mcp.provisioning.routing import FlyReplayTarget, PrivateVaultTarget
from creek_mcp.provisioning.secret_guard import SERIALIZATION_GUARD, SerializationGuard

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from datetime import datetime
    from pathlib import Path

    from creek_mcp.provisioning.models import ProvisioningJob
    from creek_mcp.provisioning.pool_sidecar import PoolSidecarPolicy

_ALLOCATION_DIGEST_LENGTH: Final[int] = 24
_MAX_TOKEN_FILE_BYTES: Final[int] = 16 * 1024
_DEFAULT_API_BASE_URL: Final[str] = "https://api.machines.dev"
_DEFAULT_REGION: Final[str] = "iad"
DEFAULT_CPU_KIND: Final[str] = "shared"
DEFAULT_CPUS: Final[int] = 1
DEFAULT_MEMORY_MB: Final[int] = 1024
DEFAULT_ROOTFS_GB: Final[int] = 1
DEFAULT_VOLUME_GB: Final[int] = 5
MIN_VOLUME_SNAPSHOT_RETENTION_DAYS: Final[int] = 1
"""The shortest daily-snapshot retention Fly accepts, in days."""
MAX_VOLUME_SNAPSHOT_RETENTION_DAYS: Final[int] = 60
"""The longest daily-snapshot retention Fly accepts, in days."""
DEFAULT_VOLUME_SNAPSHOT_RETENTION_DAYS: Final[int] = MIN_VOLUME_SNAPSHOT_RETENTION_DAYS
"""How long Fly keeps each vault volume's daily snapshot (#2215).

A snapshot is a full copy of the vault that outlives the vault: Fly has no
snapshot delete, so after a vault is deleted its last snapshot remains until
it ages out. The default is the shortest retention Fly allows; a lost host
still costs at most the last day's imports.
"""
_SNAPSHOT_RETENTION_DRIFT: Final[str] = "volume.snapshot_retention"
_AUTO_BACKUP_DRIFT: Final[str] = "volume.auto_backup_enabled"
_DEFAULT_VAULT_PORT: Final[int] = 8823
_DEFAULT_READINESS_TIMEOUT_SECONDS: Final[int] = 20
READINESS_WAIT_MARGIN_SECONDS: Final[float] = 5.0
"""Read-time slack past the readiness wait Fly is asked to hold (#2197).

Fly's ``wait`` holds the request open for up to the readiness budget, so the
client reading its answer allows this much longer: Fly's own 408 arrives
before the client gives up, and a slow but in-budget boot is routed.
"""
_VAULT_MOUNT: Final[str] = "/vault"
_MANAGED_VAULT_MARKER: Final[str] = "1"
_FLY_ABSENT_STATUS: Final[int] = 404
"""Fly's upstream resource-absence response; never exposed on Creek's wire."""
# Fly refused the credential itself: revoked, expired, or under-scoped (#1866).
_FLY_AUTHENTICATION_STATUSES: Final[frozenset[int]] = frozenset({401, 403})
_DELETED_VOLUME_STATES: Final[frozenset[str]] = frozenset(
    {
        "scheduling_destroy",
        "fork_cleanup",
        "waiting_for_detach",
        "pending_destroy",
        "destroying",
        "destroyed",
    }
)
"""Fly retains soft-deleted volumes in inventory during provider-side cleanup.

Matches superfly/fly-go's flaps/flaps_volumes.go destroyedVolumeStates, plus
the terminal state. App absence still gates a confirmed deletion receipt.
"""
_IMMUTABLE_IMAGE_RE: Final[re.Pattern[str]] = re.compile(r"[^@\s]+@sha256:[0-9a-f]{64}")
_CONSUMER_TOKENS_PATH: Final[str] = "/run/secrets/creek_consumer_tokens"
_REPLAY_STATE_PATH: Final[str] = "/run/secrets/creek_replay_state"
_TLS_CERTIFICATE_PATH: Final[str] = "/run/secrets/tls.crt"
_TLS_PRIVATE_KEY_PATH: Final[str] = "/run/secrets/tls.key"
_POLICY_OWNED_CONFIG_KEYS: Final[frozenset[str]] = frozenset(
    {
        "image",
        "env",
        "processes",
        "init",
        "user",
        "guest",
        "services",
        "restart",
        "files",
    }
)
"""Machine config the control plane derives from policy and may converge (#1869)."""
_IDENTITY_CONFIG_KEYS: Final[frozenset[str]] = frozenset(
    {"rootfs", "mounts", "metadata"}
)
"""Machine config that binds it to one allocation; never converged (#1869)."""
_RUNTIME_CONFIG_KEYS: Final[tuple[str, ...]] = ("env", "processes", "init", "user")
_FILE_KEYS: Final[frozenset[str]] = frozenset({"guest_path", "raw_value"})
_RECORDED_FILE_KEYS: Final[frozenset[str]] = frozenset(
    {"guest_path", "raw_value_sha256"}
)
_ENV_NAME_RE: Final[re.Pattern[str]] = re.compile(r"[A-Z][A-Z0-9_]{0,63}")
_ABSENT: Final[object] = object()
_FLY_PROVIDER: Final[str] = "fly"
_FLY_DELETED_CLASSES: Final[tuple[ResourceClass, ...]] = (
    ResourceClass.CREDENTIAL,
    ResourceClass.MACHINE,
    ResourceClass.VOLUME,
    ResourceClass.APP,
)
FLY_API_ENDPOINTS: Final[frozenset[tuple[str, str]]] = frozenset(
    {
        ("POST", "/v1/apps"),
        ("GET", "/v1/apps"),
        ("GET", "/v1/apps/{app}"),
        ("DELETE", "/v1/apps/{app}"),
        ("POST", "/v1/apps/{app}/machines"),
        ("GET", "/v1/apps/{app}/machines"),
        ("POST", "/v1/apps/{app}/machines/{machine}"),
        ("GET", "/v1/apps/{app}/machines/{machine}/wait"),
        ("POST", "/v1/apps/{app}/machines/{machine}/start"),
        ("POST", "/v1/apps/{app}/machines/{machine}/stop"),
        ("DELETE", "/v1/apps/{app}/machines/{machine}"),
        ("POST", "/v1/apps/{app}/volumes"),
        ("GET", "/v1/apps/{app}/volumes"),
        ("PUT", "/v1/apps/{app}/volumes/{volume}"),
        ("DELETE", "/v1/apps/{app}/volumes/{volume}"),
    }
)
"""Every ``(method, path template)`` the control plane may send to Fly (#2212).

The driver's token reaches every vault in the organisation, and the Machines
API behind it can run a command inside a Machine (``exec``) or list and
restore volume snapshots. None of that is on this list, and
:meth:`FlyProviderDriver._request` refuses anything not on it before a byte is
sent, so calling a new endpoint is an edit here that a reviewer sees — and that
``tests/test_fly_endpoint_allowlist.py`` pins against its own copy. Query
strings are not part of a template. The one volume update (``PUT``, #2215)
changes only a volume's snapshot settings; ``snapshots`` stays a reserved
segment, so no snapshot can be listed, taken or restored through it.
"""

_FLY_PATH_PARAMETER: Final[re.Pattern[str]] = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*")
"""What a ``{name}`` segment of an allowlisted template may be filled with."""

_FLY_RESERVED_SEGMENTS: Final[frozenset[str]] = frozenset(
    {"exec", "ssh", "snapshots", "fork", "secrets", "lease", "cordon"}
)
"""Names never accepted as a template parameter, so ``{machine}`` is not ``exec``."""


def _fills(template: str, segment: str) -> bool:
    """Report whether one path *segment* satisfies one template segment."""
    if template.startswith("{") and template.endswith("}"):
        return (
            _FLY_PATH_PARAMETER.fullmatch(segment) is not None
            and segment not in _FLY_RESERVED_SEGMENTS
        )
    return template == segment


def fly_endpoint_of(method: str, path: str) -> tuple[str, str] | None:
    """Return the allowlisted endpoint *method* and *path* call, if any.

    Args:
        method: The HTTP method.
        path: The request path, with or without a query string.

    Returns:
        The matching :data:`FLY_API_ENDPOINTS` entry, or ``None``.
    """
    segments = path.split("?", 1)[0].split("/")
    for endpoint in FLY_API_ENDPOINTS:
        allowed_method, template = endpoint
        expected = template.split("/")
        if (
            allowed_method == method
            and len(expected) == len(segments)
            and all(map(_fills, expected, segments))
        ):
            return endpoint
    return None


_MACHINE_STATES: Final[dict[str, ResourceState]] = {
    "started": ResourceState.RUNNING,
    "starting": ResourceState.RUNNING,
    "stopped": ResourceState.STOPPED,
    "stopping": ResourceState.STOPPED,
    "suspended": ResourceState.STOPPED,
    "destroyed": ResourceState.DESTROYED,
}


@unique
class FlyCredentialScope(StrEnum):
    """Credential kinds relevant to a multi-app provisioning controller."""

    ORG_DEPLOY = "org_deploy"
    PERSONAL = "personal"


@dataclass(frozen=True, slots=True)
class FlyCredential:
    """One short-lived, organization-scoped Fly deploy credential."""

    token: str = field(repr=False)
    organization: str
    scope: FlyCredentialScope
    expires_at: datetime
    serialization_guard: SerializationGuard = field(
        default=SERIALIZATION_GUARD, init=False, repr=False, compare=False
    )

    def __post_init__(self) -> None:
        """Reject broad, blank, or time-unbounded provider credentials."""
        if not self.token.strip():
            raise ValueError("Fly credential token must not be blank")
        if not self.organization.strip():
            raise ValueError("Fly credential organization must not be blank")
        if self.scope is not FlyCredentialScope.ORG_DEPLOY:
            raise ValueError("Fly provisioning requires an org-scoped deploy token")
        if self.expires_at.tzinfo is None:
            raise ValueError("Fly credential expiry must be timezone-aware")

    @classmethod
    def from_file(
        cls,
        path: Path,
        *,
        organization: str,
        scope: FlyCredentialScope,
        expires_at: datetime,
    ) -> FlyCredential:
        """Load a provider token from one owner-only regular file."""
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        try:
            descriptor = os.open(path, flags)
        except OSError as exc:
            raise ValueError("Fly credential file is unreadable") from exc
        try:
            metadata = os.fstat(descriptor)
            if not stat.S_ISREG(metadata.st_mode) or metadata.st_mode & 0o077:
                raise ValueError("Fly credential file must be owner-only and regular")
            raw = os.read(descriptor, _MAX_TOKEN_FILE_BYTES + 1)
        finally:
            os.close(descriptor)
        if len(raw) > _MAX_TOKEN_FILE_BYTES:
            raise ValueError("Fly credential file is too large")
        try:
            token = raw.decode("utf-8").strip()
        except UnicodeError as exc:
            raise ValueError("Fly credential file is not UTF-8") from exc
        return cls(token, organization, scope, expires_at)


@dataclass(frozen=True, slots=True)
class FlyRuntimeSecrets:
    """Secret-manager output installed as files in one Machine.

    ``pool`` is the activation's stored pool bundle (ADR-0016 Decision 1 items
    1 to 3): the model package manifest, ``CREEK_POOL_URL`` and the pool
    credential, versioned per activation.  ``_runtime_config`` and
    ``_runtime_secret_files`` read it from here rather than from the fleet
    policy, so ``_verify_machine`` compares every Machine against its own
    activation's stored version and a fleet re-pin rejects nothing until that
    activation is rolled.  ``None`` is the pool-free path: a self-hosted-shaped
    allocation, and the standing O3 fallback, both unchanged.

    ``mcp_oauth`` is the activation's stored MCP resource-server settings
    (#1974), read the same way: present, the Machine environment carries
    ``CREEK_MCP_RESOURCE_URL`` and ``CREEK_MCP_AUTHORIZATION_SERVER`` exactly;
    ``None`` — every activation issued before #1974 — it carries neither, so
    an existing vault keeps verifying until it is rolled.

    ``serialization_guard`` makes ``dataclasses.asdict`` and ``pickle`` refuse
    the bundle: ``repr=False`` alone would let either yield it in clear (#1919).
    """

    consumer_credential: str = field(repr=False)
    replay_state: str = field(repr=False)
    consumer_registry: bytes = field(repr=False)
    tls_certificate: bytes = field(repr=False)
    tls_private_key: bytes = field(repr=False)
    pool: PoolRuntimeBundle | None = field(default=None, repr=False)
    mcp_oauth: McpOAuthSettings | None = field(default=None, repr=False)
    serialization_guard: SerializationGuard = field(
        default=SERIALIZATION_GUARD, init=False, repr=False, compare=False
    )

    def __post_init__(self) -> None:
        """Refuse incomplete bundles before creating a billable resource."""
        values = (
            self.consumer_credential.encode(),
            self.replay_state.encode(),
            self.consumer_registry,
            self.tls_certificate,
            self.tls_private_key,
        )
        if any(not value for value in values):
            raise ValueError("Fly runtime secret bundle must be complete")
        if not is_replay_state(self.replay_state):
            raise ValueError("Fly replay state is invalid")


class FlySecretManager(Protocol):
    """Idempotent secret-manager boundary used by the provider lifecycle."""

    def issue(
        self,
        activation_id: str,
        consumer_identity: str,
        *,
        requester_identity: str,
    ) -> FlyRuntimeSecrets:
        """Return the same bundle for repeated calls for one activation."""

    def revoke(self, activation_id: str) -> None:
        """Idempotently make the activation's consumer credential unusable."""


class McpOAuthRecords(Protocol):
    """The record half of an allocation's MCP OAuth roll (#1974, #2004)."""

    def roll_mcp_oauth(self, activation_id: str) -> McpOAuthSettings:
        """Write the rolled settings into one activation's stored record."""

    def mcp_oauth_is_current(self, settings: McpOAuthSettings) -> bool:
        """Return whether a record holding *settings* needs no roll."""


class RefusingSecretManager:
    """A secret manager for fleet processes, which never provision or revoke.

    It lets the fleet CLI construct ``FlyProviderDriver`` for inventory and
    stop calls while making any accidental ``provision``/``delete`` fail
    closed with a non-retryable provider rejection.
    """

    def issue(
        self,
        activation_id: str,
        consumer_identity: str,
        *,
        requester_identity: str = "",
    ) -> Never:
        """Refuse to mint runtime secrets outside the provisioning worker."""
        del activation_id, consumer_identity, requester_identity
        raise ProviderError(FailureReason.PROVIDER_REJECTED, retryable=False)

    def revoke(self, activation_id: str) -> Never:
        """Refuse to revoke credentials outside the provisioning worker."""
        del activation_id
        raise ProviderError(FailureReason.PROVIDER_REJECTED, retryable=False)


@dataclass(frozen=True, slots=True)
class FlyProviderPolicy:
    """Configurable Fly allocation policy; values are not protocol constants."""

    organization: str
    image: str
    routing_public_url: str | None = None
    api_base_url: str = _DEFAULT_API_BASE_URL
    region: str = _DEFAULT_REGION
    app_prefix: str = "creek-vault"
    cpu_kind: str = DEFAULT_CPU_KIND
    cpus: int = DEFAULT_CPUS
    memory_mb: int = DEFAULT_MEMORY_MB
    rootfs_size_gb: int = DEFAULT_ROOTFS_GB
    volume_size_gb: int = DEFAULT_VOLUME_GB
    volume_snapshot_retention_days: int = DEFAULT_VOLUME_SNAPSHOT_RETENTION_DAYS
    vault_port: int = _DEFAULT_VAULT_PORT
    readiness_timeout_seconds: int = _DEFAULT_READINESS_TIMEOUT_SECONDS
    discover_organization_apps: bool = False
    fly_replay_enabled: bool = False
    pool_sidecar: PoolSidecarPolicy | None = None

    def __post_init__(self) -> None:
        """Validate configuration before any provider request is possible."""
        text_values = (
            self.organization,
            self.image,
            self.api_base_url,
            self.region,
            self.app_prefix,
            self.cpu_kind,
        )
        if any(not value.strip() for value in text_values):
            raise ValueError("Fly provider policy strings must not be blank")
        if _IMMUTABLE_IMAGE_RE.fullmatch(self.image) is None:
            raise ValueError("Fly provider image must use an immutable sha256 digest")
        try:
            api_url = httpx.URL(self.api_base_url)
        except httpx.InvalidURL as exc:
            raise ValueError("Fly provider API URL must use HTTPS") from exc
        if api_url.scheme != "https" or api_url.host is None:
            raise ValueError("Fly provider API URL must use HTTPS")
        positive = (
            self.cpus,
            self.memory_mb,
            self.rootfs_size_gb,
            self.volume_size_gb,
            self.vault_port,
            self.readiness_timeout_seconds,
        )
        if any(value <= 0 for value in positive):
            raise ValueError("Fly provider numeric policy values must be positive")
        _validate_snapshot_retention(self.volume_snapshot_retention_days)
        if not isinstance(self.discover_organization_apps, bool):
            raise ValueError("Fly organization discovery flag must be boolean")
        if not isinstance(self.fly_replay_enabled, bool):
            raise ValueError("Fly replay flag must be boolean")
        if self.routing_public_url is not None:
            _validate_public_route_url(self.routing_public_url)
        if self.pool_sidecar is not None and not self.fly_replay_enabled:
            # Only the replay runtime's root bootstrap can launch the sidecar
            # and keep its key from the vault's user (#1896).
            raise ValueError("the pool sidecar requires the Fly replay runtime")


def _validate_snapshot_retention(days: object) -> None:
    """Refuse a snapshot retention Fly would not accept (#2215).

    Raises:
        ValueError: When *days* is not an integer from 1 to 60.
    """
    if (
        not isinstance(days, int)
        or isinstance(days, bool)
        or not MIN_VOLUME_SNAPSHOT_RETENTION_DAYS
        <= days
        <= MAX_VOLUME_SNAPSHOT_RETENTION_DAYS
    ):
        raise ValueError(
            "Fly volume snapshot retention must be from "
            f"{MIN_VOLUME_SNAPSHOT_RETENTION_DAYS} to "
            f"{MAX_VOLUME_SNAPSHOT_RETENTION_DAYS} days"
        )


@dataclass(frozen=True, slots=True)
class VaultVolumePlan:
    """One vault volume's snapshot settings against policy (#2215).

    Attributes:
        volume_id: The Fly volume id.
        drift: Sorted names of the snapshot settings that differ from policy
            (``volume.snapshot_retention``, ``volume.auto_backup_enabled``);
            empty when the volume is current.
    """

    volume_id: str
    drift: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class _AllocationRef:
    """Deterministic provider names derived from one activation."""

    activation_id: str
    allocation_id: str
    app_name: str
    volume_name: str
    machine_name: str


@dataclass(frozen=True, slots=True)
class VaultMachinePlan:
    """One vault Machine's convergence classification, free of secret values.

    Attributes:
        machine_id: The Fly Machine id.
        stopped: Whether the Machine is ``stopped``, the only state updated.
        identity_exact: Whether name, region, metadata, root filesystem, the
            single mount on the allocation's own volume, an immutable image
            and secret files its own record reproduces all hold (#1869).
        drift: Sorted names of the policy-owned fields that differ from the
            current policy (``env.<NAME>`` per environment entry); empty when
            the Machine is current or its identity is not exact.
        config: The observed config with every secret file value replaced by
            its SHA-256 digest (see :func:`content_free_config`).
        fingerprint: :func:`config_fingerprint` of *config*.
    """

    machine_id: str
    stopped: bool
    identity_exact: bool
    drift: tuple[str, ...]
    config: Mapping[str, Any] = field(repr=False)
    fingerprint: str


def content_free_config(config: Mapping[str, Any]) -> dict[str, Any]:
    """Return *config* with each file's ``raw_value`` replaced by its digest.

    The result can be written to an operator journal and printed in tests:
    every secret the Machine carries travels as a file, so no secret value
    survives.  A digest of a high-entropy credential does not reveal it.

    Args:
        config: One Machine config as Fly returns it.

    Returns:
        A copy whose ``files`` entries carry ``raw_value_sha256`` instead.
    """
    free = dict(config)
    files = config.get("files")
    if isinstance(files, list):
        free["files"] = [_content_free_file(item) for item in files]
    return free


def config_fingerprint(config: Mapping[str, Any]) -> str:
    """Return the SHA-256 of *config*'s canonical JSON form.

    Args:
        config: A content-free Machine config.

    Returns:
        The lowercase hex digest.
    """
    canonical = json.dumps(config, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


def _content_free_file(item: object) -> object:
    """Return one Machine file entry with its value replaced by a digest."""
    if not isinstance(item, dict) or "raw_value" not in item:
        return item
    free = {key: value for key, value in item.items() if key != "raw_value"}
    free["raw_value_sha256"] = _raw_value_digest(item["raw_value"])
    return free


def _raw_value_digest(value: object) -> str:
    """Return the digest a content-free file entry records for *value*."""
    return hashlib.sha256(json.dumps(value).encode()).hexdigest()


class FlyProviderDriver:
    """Idempotent Fly app, Machine, encrypted-volume, and shutdown lifecycle."""

    def __init__(
        self,
        policy: FlyProviderPolicy,
        credential: FlyCredential,
        secrets: FlySecretManager,
        client: httpx.Client | None = None,
        *,
        pool_credentials: PoolCredentialInventory | None = None,
    ) -> None:
        """Bind policy and secret boundaries without exposing their contents.

        *pool_credentials* is the vendor key listing of ADR-0016 Decision 1
        item 3, injected so the fleet report can flag a surviving credential;
        absent, no credential is inventoried.
        """
        if credential.organization != policy.organization:
            raise ValueError("Fly credential organization does not match policy")
        self._policy = policy
        self._credential = credential
        self._secrets = secrets
        self._pool_credentials = pool_credentials
        self._client = client or httpx.Client(
            base_url=policy.api_base_url,
            timeout=httpx.Timeout(30),
        )

    def with_secret_manager(self, secrets: FlySecretManager) -> FlyProviderDriver:
        """Return a driver over the same policy and transport with *secrets*.

        The vault converge (#1869) runs over read-only records, so it can
        never issue, rotate or revoke the consumer credential.

        Args:
            secrets: The record reader to use instead.

        Returns:
            The new driver; it shares this driver's provider transport.
        """
        return FlyProviderDriver(
            self._policy,
            self._credential,
            secrets,
            self._client,
            pool_credentials=self._pool_credentials,
        )

    def provision(self, job: ProvisioningJob) -> ProviderAllocation:
        """Reconcile exactly one stopped allocation for *job*'s activation."""
        vault_url = self._public_vault_url()
        reference = self._reference(job.activation_id)
        runtime_secrets = self._secrets.issue(
            job.activation_id,
            job.consumer_identity,
            requester_identity=job.requester_identity,
        )
        self._ensure_app(reference)
        volume = self._ensure_volume(reference)
        self._ensure_machine(
            reference,
            volume_id=self._identifier(volume, "volume"),
            runtime_secrets=runtime_secrets,
        )
        return ProviderAllocation(
            allocation_id=reference.allocation_id,
            vault_url=vault_url,
            consumer_credential=runtime_secrets.consumer_credential,
        )

    def prepare_route(self, allocation: RoutableAllocation) -> PrivateVaultTarget:
        """Start and wait for one store-owned allocation, then derive its target."""
        if self._policy.fly_replay_enabled:
            self._rejected("private routing is disabled for Fly replay allocations")
        reference, ready = self._prepare_machine(allocation)
        machine_id = self._identifier(ready, "Machine")
        return PrivateVaultTarget(
            f"https://{machine_id}.vm.{reference.app_name}.internal:"
            f"{self._policy.vault_port}"
        )

    def prepare_replay(self, allocation: RoutableAllocation) -> FlyReplayTarget:
        """Start one isolated vault and return only its Fly replay coordinates."""
        if not self._policy.fly_replay_enabled:
            self._rejected("Fly replay is disabled for private TLS allocations")
        reference, ready = self._prepare_machine(allocation)
        return FlyReplayTarget(
            app_name=reference.app_name,
            machine_id=self._identifier(ready, "Machine"),
        )

    def _prepare_machine(
        self,
        allocation: RoutableAllocation,
    ) -> tuple[_AllocationRef, Mapping[str, Any]]:
        """Converge and revalidate the exact store-owned Machine generation.

        A Machine already ``started`` when first read is routed from that read:
        its custody was just verified and no start ran that could change it.
        Every proxied vault request routes, so waiting and re-reading a warm
        Machine spends Fly Machines API calls on nothing -- and the readiness
        wait is the one Fly rate-limits first, which turned a burst of vault
        requests into 429s and then 503s.
        """
        reference = self._reference(allocation.activation_id)
        if allocation.provider_allocation_id != reference.allocation_id:
            self._rejected("provider allocation identity does not match activation")
        self._require_app(reference)
        machine = self._require_machine(reference)
        volume = self._require_volume(reference)
        runtime_secrets = self._secrets.issue(
            allocation.activation_id,
            allocation.consumer_identity,
            requester_identity=allocation.requester_identity,
        )
        self._verify_routable(
            machine,
            reference,
            self._identifier(volume, "volume"),
            runtime_secrets,
        )
        if str(machine.get("state")) == "started":
            return reference, machine
        if str(machine.get("state")) != "starting":
            self._change_machine_state(reference, machine, "start")
        self._wait_until_started(reference, machine)
        self._require_app(reference)
        ready = self._require_machine(reference)
        ready_volume = self._require_volume(reference)
        self._verify_routable(
            ready,
            reference,
            self._identifier(ready_volume, "volume"),
            runtime_secrets,
        )
        if str(ready.get("state")) != "started":
            self._unavailable("Fly Machine readiness did not converge")
        return reference, ready

    def roll_mcp_oauth(
        self,
        allocation: RoutableAllocation,
        records: McpOAuthRecords,
    ) -> bool:
        """Move one allocation onto the MCP OAuth settings its record rolls to.

        Two transitions, each recognized exactly.  #1974's: a Machine that is
        exactly the legacy shape (its record's environment without the two
        settings).  #2004's: a Machine exactly its record while that record
        holds the shared edge resource and *records* moves shared records to
        their own ``<edge>/a/<slug>/mcp`` — or exactly that shared resource
        while its record already names the per-allocation one, which is the
        roll interrupted between record and Machine.  A stopped Machine in one
        of those shapes has *records* write its record, then is updated in
        place — still stopped, so the next route starts it — to exactly that
        record's environment.  A Machine already exactly matching a record
        *records* calls current is left alone, even while running.  Anything
        else is drift and refused before either half is written; a running
        Machine is refused retryably, with record and Machine untouched, so it
        keeps routing until it scales to zero.

        Args:
            allocation: The store-owned allocation to roll.
            records: The writer of its encrypted record.

        Returns:
            ``True`` when the Machine was updated, ``False`` when it already
            carried its record's current settings.
        """
        reference = self._reference(allocation.activation_id)
        if allocation.provider_allocation_id != reference.allocation_id:
            self._rejected("provider allocation identity does not match activation")
        self._require_app(reference)
        machine = self._require_machine(reference)
        volume_id = self._identifier(self._require_volume(reference), "volume")
        stored = self._stored_secrets(allocation)
        exact = self._machine_is_exact(machine, reference, volume_id, stored)
        if (
            exact
            and stored.mcp_oauth is not None
            and records.mcp_oauth_is_current(stored.mcp_oauth)
        ):
            return False
        if not exact:
            self._verify_pre_roll(machine, reference, volume_id, stored)
        if str(machine.get("state")) != "stopped":
            self._unavailable("Fly Machine must be stopped before it is rolled")
        records.roll_mcp_oauth(allocation.activation_id)
        rolled = self._stored_secrets(allocation)
        if rolled.mcp_oauth is None:
            self._rejected("activation record carries no MCP OAuth settings")
        self._update_machine(
            reference,
            machine,
            self._machine_request(
                reference, volume_id=volume_id, runtime_secrets=rolled
            ),
        )
        self._verify_machine(
            self._require_machine(reference), reference, volume_id, rolled
        )
        return True

    def policy_fingerprint(self) -> str:
        """Return the SHA-256 of this driver's whole provider policy (#2208).

        The release converger names each release's journal after it, so a new
        vault image or any change to what a vault Machine is created with
        starts a new journal.  The policy holds no secret; only the digest
        leaves this method.

        Returns:
            The lowercase hex digest.
        """
        canonical = json.dumps(
            dataclasses.asdict(self._policy),
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        )
        return hashlib.sha256(canonical.encode()).hexdigest()

    def plan_vault_machine(self, allocation: RoutableAllocation) -> VaultMachinePlan:
        """Classify one store-owned allocation's Machine against policy (#1869).

        Read-only: lists the app, Machine and volume and reads the record.

        Args:
            allocation: The store-owned allocation to inspect.

        Returns:
            The Machine's content-free plan.
        """
        reference = self._owned_reference(allocation)
        machine, volume_id, secrets = self._inspect(reference, allocation)
        return self._plan(machine, reference, volume_id, secrets)

    def converge_vault_machine(
        self,
        allocation: RoutableAllocation,
        plan: VaultMachinePlan,
    ) -> VaultMachinePlan:
        """Update one stopped, identity-exact Machine to policy, then verify it.

        The Machine is re-read first and must still be exactly *plan*: a
        Machine that changed, started or was replaced since it was planned is
        refused retryably.  The update keeps the Machine stopped, keeps its
        mount on the same volume, and writes secret files only from the
        allocation's existing record.

        Args:
            allocation: The store-owned allocation.
            plan: The plan the operator saw, from :meth:`plan_vault_machine`.

        Returns:
            The converged Machine's plan, whose fingerprint a rollback needs.
        """
        reference = self._owned_reference(allocation)
        machine, volume_id, secrets = self._inspect(reference, allocation)
        current = self._plan(machine, reference, volume_id, secrets)
        if (current.machine_id, current.fingerprint) != (
            plan.machine_id,
            plan.fingerprint,
        ):
            self._unavailable("Fly Machine changed since it was planned")
        converged = self._converge(reference, machine, current, volume_id, secrets)
        return self._plan(converged, reference, volume_id, secrets)

    def verify_vault_machine_ready(self, allocation: RoutableAllocation) -> None:
        """Start one converged Machine and prove it exact and ``started``.

        The same verification and bounded readiness wait a route performs.
        The Machine is left running; the vault's own idle exit (#2204)
        stops it, since its proxy autostop is off (#2310).

        Args:
            allocation: The store-owned allocation.
        """
        self._prepare_machine(allocation)

    def plan_vault_volume(self, allocation: RoutableAllocation) -> VaultVolumePlan:
        """Compare one allocation's volume snapshot settings with policy (#2215).

        Read-only. The volume must still pass the custody checks a route
        applies; only its snapshot settings are compared here, so a stale
        setting never refuses a route.

        Args:
            allocation: The store-owned allocation to inspect.

        Returns:
            The volume's content-free plan.
        """
        volume = self._require_volume(self._owned_reference(allocation))
        return VaultVolumePlan(
            self._identifier(volume, "volume"), self._snapshot_drift(volume)
        )

    def converge_vault_volume(
        self, allocation: RoutableAllocation, plan: VaultVolumePlan
    ) -> None:
        """Put one volume's snapshot settings on policy, then verify the answer.

        Only the snapshot settings are sent: the volume is not detached,
        resized or replaced, and its Machine is neither stopped nor restarted.
        A new retention applies to snapshots taken after the change; Fly keeps
        each earlier snapshot for the retention it was taken under.

        Args:
            allocation: The store-owned allocation.
            plan: The plan from :meth:`plan_vault_volume`.
        """
        reference = self._owned_reference(allocation)
        volume = self._require_volume(reference)
        if self._identifier(volume, "volume") != plan.volume_id:
            self._unavailable("Fly volume changed since it was planned")
        if not self._snapshot_drift(volume):
            return
        response = self._request(
            "PUT",
            f"/v1/apps/{reference.app_name}/volumes/{plan.volume_id}",
            expected=(200,),
            payload=self._snapshot_settings(),
        )
        if self._snapshot_drift(self._object(response, "Fly volume")):
            self._rejected("Fly volume did not take the snapshot policy")

    def _snapshot_settings(self) -> dict[str, Any]:
        """Return the snapshot fields every vault volume carries (#2215)."""
        return {
            "snapshot_retention": self._policy.volume_snapshot_retention_days,
            "auto_backup_enabled": True,
        }

    def _snapshot_drift(self, volume: Mapping[str, Any]) -> tuple[str, ...]:
        """Name each snapshot setting of *volume* that differs from policy."""
        drift: list[str] = []
        if volume.get("auto_backup_enabled") is not True:
            drift.append(_AUTO_BACKUP_DRIFT)
        retention = volume.get("snapshot_retention")
        if isinstance(retention, bool) or retention != (
            self._policy.volume_snapshot_retention_days
        ):
            drift.append(_SNAPSHOT_RETENTION_DRIFT)
        return tuple(drift)

    def restore_vault_machine(
        self,
        allocation: RoutableAllocation,
        prior: Mapping[str, Any],
        *,
        prior_fingerprint: str,
        converged_fingerprint: str,
    ) -> bool:
        """Put one converged, stopped Machine back to its recorded prior config.

        Secret files are rebuilt from the allocation's record and must match
        the recorded digests, and the result must still be this allocation's
        exact identity, so a rollback can neither rotate a credential nor
        move the mount.

        Args:
            allocation: The store-owned allocation.
            prior: The content-free config recorded before the converge.
            prior_fingerprint: :func:`config_fingerprint` of *prior*.
            converged_fingerprint: The fingerprint recorded after the converge.

        Returns:
            ``True`` when restored now, ``False`` when already the prior.
        """
        reference = self._owned_reference(allocation)
        machine, volume_id, secrets = self._inspect(reference, allocation)
        current = self._plan(machine, reference, volume_id, secrets)
        if current.fingerprint == prior_fingerprint:
            return False
        if current.fingerprint != converged_fingerprint:
            self._rejected("Fly Machine changed since it was converged")
        if not current.stopped:
            self._unavailable("Fly Machine must be stopped before it is restored")
        candidate = {
            "name": reference.machine_name,
            "region": self._policy.region,
            "config": self._restorable_config(prior, secrets),
        }
        if not self._machine_identity_is_exact(
            candidate, reference, volume_id, secrets
        ):
            self._rejected("recorded Fly Machine config is not this allocation")
        self._update_machine(reference, machine, candidate | {"skip_launch": True})
        restored = self._plan(
            self._require_machine(reference), reference, volume_id, secrets
        )
        if restored.fingerprint != prior_fingerprint:
            self._rejected("Fly Machine did not restore exactly")
        return True

    def _owned_reference(self, allocation: RoutableAllocation) -> _AllocationRef:
        """Return *allocation*'s names, refusing a foreign provider allocation."""
        reference = self._reference(allocation.activation_id)
        if allocation.provider_allocation_id != reference.allocation_id:
            self._rejected("provider allocation identity does not match activation")
        return reference

    def _inspect(
        self,
        reference: _AllocationRef,
        allocation: RoutableAllocation,
    ) -> tuple[Mapping[str, Any], str, FlyRuntimeSecrets]:
        """Return the allocation's one Machine, its volume id and its record."""
        self._require_app(reference)
        machine = self._require_machine(reference)
        volume_id = self._identifier(self._require_volume(reference), "volume")
        return machine, volume_id, self._stored_secrets(allocation)

    def _plan(
        self,
        machine: Mapping[str, Any],
        reference: _AllocationRef,
        volume_id: str,
        runtime_secrets: FlyRuntimeSecrets,
    ) -> VaultMachinePlan:
        """Classify *machine* without changing anything."""
        config = machine.get("config")
        if not isinstance(config, dict):
            self._rejected("Fly Machine has no inspectable config")
        free = content_free_config(config)
        identity = self._machine_identity_is_exact(
            machine, reference, volume_id, runtime_secrets
        )
        return VaultMachinePlan(
            machine_id=self._identifier(machine, "Machine"),
            stopped=machine.get("state") == "stopped",
            identity_exact=identity,
            drift=(
                self._policy_drift(config, reference, volume_id, runtime_secrets)
                if identity
                else ()
            ),
            config=free,
            fingerprint=config_fingerprint(free),
        )

    def _converge(
        self,
        reference: _AllocationRef,
        machine: Mapping[str, Any],
        plan: VaultMachinePlan,
        volume_id: str,
        runtime_secrets: FlyRuntimeSecrets,
    ) -> Mapping[str, Any]:
        """Update one planned Machine in place to policy; return it verified."""
        if not plan.identity_exact:
            self._rejected("Fly Machine does not match allocation identity")
        if not plan.stopped:
            self._unavailable("Fly Machine must be stopped before it is converged")
        self._update_machine(
            reference,
            machine,
            self._machine_request(
                reference, volume_id=volume_id, runtime_secrets=runtime_secrets
            ),
        )
        converged = self._require_machine(reference)
        self._verify_machine(converged, reference, volume_id, runtime_secrets)
        return converged

    def _update_machine(
        self,
        reference: _AllocationRef,
        machine: Mapping[str, Any],
        payload: Mapping[str, Any],
    ) -> None:
        """Replace one Machine's config through Fly's update endpoint."""
        self._request(
            "POST",
            f"/v1/apps/{reference.app_name}/machines/"
            f"{self._identifier(machine, 'Machine')}",
            expected=(200,),
            payload=payload,
        )

    def _verify_pre_roll(
        self,
        machine: Mapping[str, Any],
        reference: _AllocationRef,
        volume_id: str,
        stored: FlyRuntimeSecrets,
    ) -> None:
        """Refuse a Machine in neither pre-roll shape of its record.

        The shapes are the legacy one (no settings) and, for a record already
        scoped to one allocation, the shared edge resource it was scoped from.
        """
        shared = None if stored.mcp_oauth is None else stored.mcp_oauth.shared_edge()
        if shared is not None and self._machine_is_exact(
            machine, reference, volume_id, dataclasses.replace(stored, mcp_oauth=shared)
        ):
            return
        legacy = dataclasses.replace(stored, mcp_oauth=None)
        self._verify_machine(machine, reference, volume_id, legacy)

    def _stored_secrets(self, allocation: RoutableAllocation) -> FlyRuntimeSecrets:
        """Return the activation's stored runtime bundle for *allocation*."""
        return self._secrets.issue(
            allocation.activation_id,
            allocation.consumer_identity,
            requester_identity=allocation.requester_identity,
        )

    def start(self, activation_id: str) -> None:
        """Idempotently start one allocation after caller authentication."""
        reference = self._reference(activation_id)
        machine = self._require_machine(reference)
        if str(machine.get("state")) in {"started", "starting"}:
            return
        self._change_machine_state(reference, machine, "start")

    def stop(self, activation_id: str) -> None:
        """Idempotently stop one allocation without detaching its volume."""
        reference = self._reference(activation_id)
        machine = self._require_machine(reference)
        if str(machine.get("state")) in {"stopped", "stopping", "suspended"}:
            return
        self._change_machine_state(reference, machine, "stop")

    def delete(
        self,
        job: ProvisioningJob,
        provider_allocation_id: str | None,
    ) -> DeletionOutcome:
        """Revoke access and reconcile the activation to zero Fly resources.

        The outcome is returned only after absence is verified, so a caller can
        treat it as provider confirmation for the deletion receipt.
        """
        reference = self._reference(job.activation_id)
        if (
            provider_allocation_id is not None
            and provider_allocation_id != reference.allocation_id
        ):
            self._rejected("provider allocation identity does not match activation")
        self._secrets.revoke(job.activation_id)
        outcome = DeletionOutcome(_FLY_PROVIDER, _FLY_DELETED_CLASSES)
        if reference.app_name not in self._organization_app_names():
            return outcome
        self._require_app(reference)
        for machine in self._matching_machines(reference):
            self._delete_machine(reference, machine)
        for volume in self._matching_volumes(reference):
            self._delete_volume(reference, volume)
        if self._matching_machines(reference) or self._matching_volumes(reference):
            self._unavailable("Fly resources remain after deletion")
        self._request(
            "DELETE",
            f"/v1/apps/{reference.app_name}",
            expected=(202, 204, _FLY_ABSENT_STATUS),
        )
        if reference.app_name in self._organization_app_names():
            self._unavailable("Fly app deletion has not converged")
        return outcome

    def list_resources(
        self,
        activation_ids: Sequence[str],
        *,
        app_names: Sequence[str] = (),
    ) -> tuple[ProviderResource, ...]:
        """Inventory the bounded known set with per-app GET calls only.

        Apps are derived from *activation_ids* and taken from *app_names* only
        when they match the derived shape ``<app_prefix>-<24 hex>`` exactly.
        Production policy also discovers names from the configured organization
        and applies that same closed pattern before issuing any per-app request.
        Every resource is grouped by the allocation id derived from the app it
        lives in, never by the metadata it claims.
        """
        prefix = f"{self._policy.app_prefix}-"
        derived = re.compile(
            rf"{re.escape(prefix)}[0-9a-f]{{{_ALLOCATION_DIGEST_LENGTH}}}"
        )
        names = {self._reference(activation).app_name for activation in activation_ids}
        names.update(name for name in app_names if derived.fullmatch(name))
        if self._policy.discover_organization_apps:
            # Complete org inventory proves missing known apps are absent;
            # Fly's direct lookup can time out after an app has been deleted.
            names = {
                name
                for name in self._organization_app_names()
                if derived.fullmatch(name)
            }
        resources: list[ProviderResource] = []
        for name in sorted(names):
            app = self._app_by_name(name)
            if app is None:
                continue
            allocation_id = f"fly-{name.removeprefix(prefix)}"
            resources.append(
                ProviderResource(
                    allocation_id,
                    ResourceClass.APP,
                    ResourceState.OTHER,
                    None,
                    None,
                    self._identifier(app, "Fly app"),
                )
            )
            machines = self._request(
                "GET", f"/v1/apps/{name}/machines", expected=(200,)
            )
            volumes = self._request("GET", f"/v1/apps/{name}/volumes", expected=(200,))
            resources.extend(
                self._machine_resource(allocation_id, machine)
                for machine in self._objects(machines, "Fly Machine list")
            )
            resources.extend(
                self._volume_resource(allocation_id, volume)
                for volume in self._objects(volumes, "Fly volume list")
            )
        resources.extend(self._pool_credential_resources(activation_ids))
        return tuple(sorted(resources, key=_resource_key))

    def _pool_credential_resources(
        self,
        activation_ids: Sequence[str],
    ) -> tuple[ProviderResource, ...]:
        """Inventory live pool credentials, so none is left behind (T11).

        Without this a credential that survived a deletion would be invisible
        to the fleet report; with it the existing orphan path flags it, because
        its allocation has no desired row.  The listing itself is a vendor call
        and so sits behind the adapter interface the attesting-provider issue
        owns; with no adapter injected there is nothing to inventory.
        """
        if self._pool_credentials is None:
            return ()
        allocations = {
            self._reference(activation).allocation_id for activation in activation_ids
        }
        return tuple(
            ProviderResource(
                record.provider_allocation_id,
                ResourceClass.CREDENTIAL,
                ResourceState.OTHER,
                None,
                None,
                record.provider_ref,
            )
            for record in self._pool_credentials.list_pool_credentials(
                sorted(allocations)
            )
        )

    def _organization_app_names(self) -> tuple[str, ...]:
        """Discover app names from the credential's one organization."""
        query = urlencode({"org_slug": self._policy.organization})
        response = self._request("GET", f"/v1/apps?{query}", expected=(200,))
        document = self._object(response, "Fly organization app inventory")
        apps = document.get("apps")
        total = document.get("total_apps")
        if (
            not isinstance(apps, list)
            or any(not isinstance(app, dict) for app in apps)
            or not isinstance(total, int)
            or isinstance(total, bool)
            or total != len(apps)
        ):
            self._unavailable("Fly organization app inventory was invalid")
        return self._validated_app_names(cast("list[Mapping[str, Any]]", apps))

    @staticmethod
    def _validated_app_names(apps: Sequence[Mapping[str, Any]]) -> tuple[str, ...]:
        """Require usable unique names before inventory can prove absence."""
        names: set[str] = set()
        for app in apps:
            name = app.get("name")
            if (
                not isinstance(name, str)
                or not name
                or name.strip() != name
                or name in names
            ):
                FlyProviderDriver._unavailable(
                    "Fly organization app inventory was invalid"
                )
            names.add(name)
        return tuple(sorted(names))

    def expected_allocation_id(self, activation_id: str) -> str:
        """Return the allocation id a provisioned *activation_id* carries."""
        return self._reference(activation_id).allocation_id

    def _machine_resource(
        self,
        allocation_id: str,
        machine: Mapping[str, Any],
    ) -> ProviderResource:
        """Map one Machine to inventory; metadata is informational only."""
        config = machine.get("config")
        config = config if isinstance(config, dict) else {}
        metadata = config.get("metadata")
        activation = (
            metadata.get("creek_activation_id") if isinstance(metadata, dict) else None
        )
        rootfs = config.get("rootfs")
        size = rootfs.get("size_gb") if isinstance(rootfs, dict) else None
        return ProviderResource(
            allocation_id,
            ResourceClass.MACHINE,
            _MACHINE_STATES.get(str(machine.get("state")), ResourceState.OTHER),
            _size_gb(size),
            activation if isinstance(activation, str) else None,
            self._identifier(machine, "Fly Machine"),
        )

    def _volume_resource(
        self,
        allocation_id: str,
        volume: Mapping[str, Any],
    ) -> ProviderResource:
        """Map one volume to inventory."""
        destroyed = volume.get("state") in _DELETED_VOLUME_STATES
        return ProviderResource(
            allocation_id,
            ResourceClass.VOLUME,
            ResourceState.DESTROYED if destroyed else ResourceState.OTHER,
            _size_gb(volume.get("size_gb")),
            None,
            self._identifier(volume, "Fly volume"),
        )

    def _ensure_app(self, reference: _AllocationRef) -> Mapping[str, Any]:
        response = self._request(
            "GET",
            f"/v1/apps/{reference.app_name}",
            expected=(200, _FLY_ABSENT_STATUS),
        )
        if response.status_code == _FLY_ABSENT_STATUS:
            self._request(
                "POST",
                "/v1/apps",
                expected=(200, 201, 422),
                payload={
                    "app_name": reference.app_name,
                    "org_slug": self._policy.organization,
                    "network": reference.allocation_id,
                },
            )
            response = self._request(
                "GET",
                f"/v1/apps/{reference.app_name}",
                expected=(200,),
            )
        app = self._object(response, "Fly app")
        self._verify_app(app, reference)
        return app

    def _require_app(self, reference: _AllocationRef) -> Mapping[str, Any]:
        """Return one existing app only when its org and custom network match."""
        app = self._app_by_name(reference.app_name)
        if app is None:
            self._unavailable("Fly allocation app is missing")
        self._verify_app(app, reference)
        return app

    def _verify_app(
        self,
        app: Mapping[str, Any],
        reference: _AllocationRef,
    ) -> None:
        """Require the dedicated organization and allocation-scoped network."""
        organization = app.get("organization")
        if not isinstance(organization, dict) or organization.get("slug") != (
            self._policy.organization
        ):
            self._rejected("Fly app organization does not match policy")
        if app.get("network") != reference.allocation_id:
            self._rejected("Fly app private network does not match allocation")

    def _ensure_volume(self, reference: _AllocationRef) -> Mapping[str, Any]:
        matches = self._matching_volumes(reference)
        if not matches:
            response = self._request(
                "POST",
                f"/v1/apps/{reference.app_name}/volumes",
                expected=(200, 201, 422),
                payload={
                    "name": reference.volume_name,
                    "region": self._policy.region,
                    "size_gb": self._policy.volume_size_gb,
                    "encrypted": True,
                    "require_unique_zone": False,
                }
                | self._snapshot_settings(),
            )
            matches = (
                self._matching_volumes(reference)
                if response.status_code == 422
                else [self._object(response, "Fly volume")]
            )
        volume = self._only(matches, "Fly volume")
        self._verify_volume(volume)
        return volume

    def _require_volume(self, reference: _AllocationRef) -> Mapping[str, Any]:
        """Return the one existing volume only when its custody policy is intact."""
        volume = self._only(self._matching_volumes(reference), "Fly volume")
        self._verify_volume(volume)
        return volume

    def _verify_volume(self, volume: Mapping[str, Any]) -> None:
        """Reject a volume that drifted from the encrypted allocation policy."""
        if (
            volume.get("region") != self._policy.region
            or volume.get("size_gb") != self._policy.volume_size_gb
            or volume.get("encrypted") is not True
            or volume.get("state") in _DELETED_VOLUME_STATES
        ):
            self._rejected("Fly volume does not match encrypted allocation policy")

    def _ensure_machine(
        self,
        reference: _AllocationRef,
        *,
        volume_id: str,
        runtime_secrets: FlyRuntimeSecrets,
    ) -> Mapping[str, Any]:
        matches = self._matching_machines(reference)
        if not matches:
            response = self._request(
                "POST",
                f"/v1/apps/{reference.app_name}/machines",
                expected=(200, 201, 422),
                payload=self._machine_request(
                    reference,
                    volume_id=volume_id,
                    runtime_secrets=runtime_secrets,
                ),
            )
            matches = (
                self._matching_machines(reference)
                if response.status_code == 422
                else [self._object(response, "Fly Machine")]
            )
        machine = self._only(matches, "Fly Machine")
        if self._machine_is_exact(machine, reference, volume_id, runtime_secrets):
            return machine
        # A retry meeting the stopped Machine it created under an older policy
        # converges it: it was never handed off, and no route reaches it (#1869).
        plan = self._plan(machine, reference, volume_id, runtime_secrets)
        return self._converge(reference, machine, plan, volume_id, runtime_secrets)

    def _machine_request(
        self,
        reference: _AllocationRef,
        *,
        volume_id: str,
        runtime_secrets: FlyRuntimeSecrets,
    ) -> dict[str, Any]:
        encoded_files = self._runtime_secret_files(runtime_secrets)
        runtime = self._runtime_config(reference, runtime_secrets)
        return {
            "name": reference.machine_name,
            "region": self._policy.region,
            "skip_launch": True,
            "config": {
                "image": self._policy.image,
                "rootfs": {
                    "size_gb": self._policy.rootfs_size_gb,
                    "persist": "never",
                },
                "guest": {
                    "cpu_kind": self._policy.cpu_kind,
                    "cpus": self._policy.cpus,
                    "memory_mb": self._policy.memory_mb,
                },
                "mounts": [
                    {"volume": volume_id, "path": _VAULT_MOUNT, "encrypted": True}
                ],
                "metadata": {
                    "creek_allocation_id": reference.allocation_id,
                    "creek_activation_id": reference.activation_id,
                },
                "files": [
                    {
                        "guest_path": path,
                        "raw_value": base64.b64encode(value).decode("ascii"),
                    }
                    for path, value in encoded_files
                ],
                "restart": {"policy": "no"},
                "services": [self._runtime_service()],
            }
            | runtime,
        }

    def _runtime_secret_files(
        self,
        runtime_secrets: FlyRuntimeSecrets,
    ) -> tuple[tuple[str, bytes], ...]:
        """Return only the secret files required by the selected runtime.

        The activation's pool files, when it has a bundle, are appended on
        **both** runtimes: the manifest and the credential's own files, in the
        bundle's declared order (Decision 6, T12).
        """
        consumer = (_CONSUMER_TOKENS_PATH, runtime_secrets.consumer_registry)
        pool = (
            ()
            if runtime_secrets.pool is None
            else pool_machine_files(runtime_secrets.pool)
        )
        if self._policy.fly_replay_enabled:
            return (
                consumer,
                (_REPLAY_STATE_PATH, runtime_secrets.replay_state.encode()),
                *pool,
            )
        return (
            consumer,
            (_TLS_CERTIFICATE_PATH, runtime_secrets.tls_certificate),
            (_TLS_PRIVATE_KEY_PATH, runtime_secrets.tls_private_key),
            *pool,
        )

    @staticmethod
    def _record_file_values(runtime_secrets: FlyRuntimeSecrets) -> dict[str, str]:
        """Return every file value the record can produce, on either runtime.

        Keyed by guest path; values are Fly's base64 ``raw_value`` form.
        """
        pool = (
            ()
            if runtime_secrets.pool is None
            else pool_machine_files(runtime_secrets.pool)
        )
        values = (
            (_CONSUMER_TOKENS_PATH, runtime_secrets.consumer_registry),
            (_REPLAY_STATE_PATH, runtime_secrets.replay_state.encode()),
            (_TLS_CERTIFICATE_PATH, runtime_secrets.tls_certificate),
            (_TLS_PRIVATE_KEY_PATH, runtime_secrets.tls_private_key),
            *pool,
        )
        return {path: base64.b64encode(value).decode("ascii") for path, value in values}

    def _runtime_config(
        self,
        reference: _AllocationRef,
        runtime_secrets: FlyRuntimeSecrets,
    ) -> dict[str, object]:
        """Return the managed marker, stored per-activation and bootstrap fields.

        Every managed Machine carries :data:`MANAGED_VAULT_ENV` (#1863). The
        non-replay path runs the image's default entry point, which
        self-hosted containers share, so the marker is the only way that
        runtime knows to refuse cloud consent. Fly coordinates alone cannot
        stand in for it: self-hosted Fly deployments have them too.

        The pool entries come from *runtime_secrets*, never from the fleet
        policy, so this stays a function of the activation (Decision 1 item 1).
        The MCP resource-server settings (#1974) are read the same way, on
        both runtimes, so ``_verify_machine`` expects them exactly when the
        activation's record has them and never otherwise.
        """
        stored = (
            {}
            if runtime_secrets.pool is None
            else pool_runtime_env(runtime_secrets.pool)
        )
        if runtime_secrets.pool is not None and self._policy.pool_sidecar is not None:
            # The attesting sidecar and its pin (#1896): present exactly when
            # this activation has a pool bundle, so ``_verify_machine`` checks
            # it is there and pinned, and a pool-free vault is unaffected.
            stored = {**stored, **self._policy.pool_sidecar.runtime_env()}
        if runtime_secrets.mcp_oauth is not None:
            stored = {**stored, **runtime_secrets.mcp_oauth.runtime_env()}
        if not self._policy.fly_replay_enabled:
            return {"env": {MANAGED_VAULT_ENV: _MANAGED_VAULT_MARKER} | stored}
        return {
            # Fly ignores config.user; process overrides need both the user
            # and command rather than inheriting config.init.exec.
            "processes": [
                {
                    "user": "root",
                    "exec": [
                        "python",
                        "-m",
                        "creek_mcp.provisioning.fly_vault_bootstrap",
                    ],
                }
            ],
            "env": {
                "CREEK_CONTAINER_FLY_REPLAY_STATE_FILE": (
                    "/run/secrets/creek_replay_state"
                ),
                "CREEK_CONTAINER_EXPECTED_FLY_APP": reference.app_name,
                "CREEK_CONTAINER_EXPECTED_FLY_REGION": self._policy.region,
                MANAGED_VAULT_ENV: _MANAGED_VAULT_MARKER,
            }
            | stored,
            "init": {},
        }

    def _runtime_service(self) -> dict[str, object]:
        """Return the exact service for ordinary private TLS or Fly replay.

        The proxy's autostop is off (#2310): it would stop a Machine whose
        background job has no request in flight. The vault exits by itself
        when idle (#2204), and autostart wakes it on the next request.
        """
        return {
            "protocol": "tcp",
            "internal_port": self._policy.vault_port,
            "ports": (
                [{"port": 443, "handlers": ["tls", "http"]}]
                if self._policy.fly_replay_enabled
                else []
            ),
            "autostart": True,
            "autostop": "off",
            "min_machines_running": 0,
        }

    def _verify_machine(
        self,
        machine: Mapping[str, Any],
        reference: _AllocationRef,
        volume_id: str,
        runtime_secrets: FlyRuntimeSecrets,
    ) -> None:
        if not isinstance(machine.get("config"), dict):
            self._rejected("Fly Machine has no inspectable config")
        if not self._machine_is_exact(machine, reference, volume_id, runtime_secrets):
            self._rejected("Fly Machine does not match allocation policy")

    def _verify_routable(
        self,
        machine: Mapping[str, Any],
        reference: _AllocationRef,
        volume_id: str,
        runtime_secrets: FlyRuntimeSecrets,
    ) -> None:
        """Admit only the exact Machine to a route; a stale one waits (#1869).

        A Machine whose identity is exact but whose policy-owned fields are
        behind is refused retryably and left untouched: routing never mutates
        it; the release converger (#2208) or the operator's converge does.
        Any identity mismatch is rejected.
        """
        if not isinstance(machine.get("config"), dict):
            self._rejected("Fly Machine has no inspectable config")
        if self._machine_is_exact(machine, reference, volume_id, runtime_secrets):
            return
        if self._machine_identity_is_exact(
            machine, reference, volume_id, runtime_secrets
        ):
            self._unavailable("Fly Machine awaits release convergence")
        self._rejected("Fly Machine does not match allocation policy")

    def _machine_identity_is_exact(
        self,
        machine: Mapping[str, Any],
        reference: _AllocationRef,
        volume_id: str,
        runtime_secrets: FlyRuntimeSecrets,
    ) -> bool:
        """Return whether *machine* is this allocation's, whatever its policy.

        Identity is the name, region, metadata, root filesystem, the single
        mount on the allocation's own volume, an immutable image, and secret
        files every one of which the record reproduces at its path; no field
        outside the policy-owned and identity sets may appear.
        """
        config = machine.get("config")
        if not isinstance(config, dict):
            return False
        image = config.get("image")
        return (
            machine.get("name") == reference.machine_name
            and machine.get("region") == self._policy.region
            and _IDENTITY_CONFIG_KEYS
            <= set(config)
            <= _IDENTITY_CONFIG_KEYS | _POLICY_OWNED_CONFIG_KEYS
            and config.get("metadata")
            == {
                "creek_allocation_id": reference.allocation_id,
                "creek_activation_id": reference.activation_id,
            }
            and config.get("rootfs")
            == {"size_gb": self._policy.rootfs_size_gb, "persist": "never"}
            and self._machine_mount_is_exact(config.get("mounts"), reference, volume_id)
            and isinstance(image, str)
            and _IMMUTABLE_IMAGE_RE.fullmatch(image) is not None
            and self._files_are_own(config.get("files"), runtime_secrets)
        )

    def _files_are_own(
        self,
        files: object,
        runtime_secrets: FlyRuntimeSecrets,
    ) -> bool:
        """Return whether every file is one the record reproduces, once each."""
        if files is None:
            return True
        if not isinstance(files, list):
            return False
        known = self._record_file_values(runtime_secrets)
        paths = [
            item.get("guest_path")
            for item in files
            if isinstance(item, dict)
            and set(item) == _FILE_KEYS
            and isinstance(item.get("guest_path"), str)
            and known.get(item["guest_path"]) == item.get("raw_value")
        ]
        return len(paths) == len(files) == len(set(paths))

    def _policy_drift(
        self,
        config: Mapping[str, Any],
        reference: _AllocationRef,
        volume_id: str,
        runtime_secrets: FlyRuntimeSecrets,
    ) -> tuple[str, ...]:
        """Return the sorted names of policy-owned fields behind policy."""
        expected = self._machine_request(
            reference, volume_id=volume_id, runtime_secrets=runtime_secrets
        )["config"]
        drift = [
            key
            for key in ("image", "guest", "restart", "files")
            if config.get(key) != expected[key]
        ]
        if not self._machine_service_is_exact(config.get("services")):
            drift.append("services")
        drift.extend(_runtime_drift(config, expected))
        return tuple(sorted(drift))

    def _restorable_config(
        self,
        prior: Mapping[str, Any],
        runtime_secrets: FlyRuntimeSecrets,
    ) -> dict[str, Any]:
        """Rebuild a recorded config's secret files from the record."""
        config = dict(prior)
        files = prior.get("files")
        if files is None:
            return config
        if not isinstance(files, list):
            self._rejected("recorded Fly Machine files are invalid")
        known = self._record_file_values(runtime_secrets)
        config["files"] = [self._restored_file(item, known) for item in files]
        return config

    def _restored_file(self, item: object, known: Mapping[str, str]) -> dict[str, str]:
        """Return one recorded file with its value rebuilt from the record."""
        if not isinstance(item, dict) or set(item) != _RECORDED_FILE_KEYS:
            self._rejected("recorded Fly Machine file is invalid")
        path = item["guest_path"]
        value = known.get(path) if isinstance(path, str) else None
        if value is None or _raw_value_digest(value) != item["raw_value_sha256"]:
            self._rejected("recorded Fly Machine file is not reproducible")
        return {"guest_path": path, "raw_value": value}

    def _machine_is_exact(
        self,
        machine: Mapping[str, Any],
        reference: _AllocationRef,
        volume_id: str,
        runtime_secrets: FlyRuntimeSecrets,
    ) -> bool:
        """Return whether *machine* is exactly *runtime_secrets*' allocation."""
        config = machine.get("config")
        if not isinstance(config, dict):
            return False
        metadata = config.get("metadata")
        files = config.get("files")
        expected_files = [
            {
                "guest_path": path,
                "raw_value": base64.b64encode(value).decode("ascii"),
            }
            for path, value in self._runtime_secret_files(runtime_secrets)
        ]
        runtime = self._runtime_config(reference, runtime_secrets)
        expected_config_keys = {
            "image",
            "rootfs",
            "guest",
            "mounts",
            "metadata",
            "files",
            "restart",
            "services",
            *runtime,
        }
        return not (
            machine.get("name") != reference.machine_name
            or machine.get("region") != self._policy.region
            or set(config) != expected_config_keys
            or config.get("image") != self._policy.image
            or metadata
            != {
                "creek_allocation_id": reference.allocation_id,
                "creek_activation_id": reference.activation_id,
            }
            or config.get("rootfs")
            != {"size_gb": self._policy.rootfs_size_gb, "persist": "never"}
            or config.get("guest")
            != {
                "cpu_kind": self._policy.cpu_kind,
                "cpus": self._policy.cpus,
                "memory_mb": self._policy.memory_mb,
            }
            or not self._machine_mount_is_exact(
                config.get("mounts"), reference, volume_id
            )
            or config.get("restart") != {"policy": "no"}
            or any(config.get(key) != value for key, value in runtime.items())
            or any(key in config for key in {"env", "init", "user"} - runtime.keys())
            or not self._machine_service_is_exact(config.get("services"))
            or files != expected_files
        )

    def _machine_mount_is_exact(
        self,
        value: object,
        reference: _AllocationRef,
        volume_id: str,
    ) -> bool:
        """Accept only the request mount or Fly's exact reviewed enrichment."""
        requested = {"volume": volume_id, "path": _VAULT_MOUNT, "encrypted": True}
        normalized = requested | {
            "size_gb": self._policy.volume_size_gb,
            "name": reference.volume_name,
        }
        return value in ([requested], [normalized])

    def _machine_service_is_exact(self, value: object) -> bool:
        """Accept the requested service and only Fly's echoed forms of it.

        The Machines API reads ``"off"`` back as ``False`` and may add
        ``force_instance_key: None`` (#2310). Any autostop that lets the
        proxy stop the Machine (``"stop"``, ``True``, ``"suspend"``) is
        policy drift, which converge rewrites.
        """
        requested = self._runtime_service()
        echoes = (
            requested,
            requested | {"autostop": False},
            requested | {"force_instance_key": None},
            requested | {"autostop": False, "force_instance_key": None},
        )
        return any(value == [echo] for echo in echoes)

    def _require_machine(self, reference: _AllocationRef) -> Mapping[str, Any]:
        if not self._app_exists(reference):
            self._unavailable("Fly allocation app is missing")
        return self._only(self._matching_machines(reference), "Fly Machine")

    def _change_machine_state(
        self,
        reference: _AllocationRef,
        machine: Mapping[str, Any],
        operation: str,
    ) -> None:
        machine_id = self._identifier(machine, "Machine")
        self._request(
            "POST",
            f"/v1/apps/{reference.app_name}/machines/{machine_id}/{operation}",
            expected=(200, 201, 204),
        )

    def _wait_until_started(
        self,
        reference: _AllocationRef,
        machine: Mapping[str, Any],
    ) -> None:
        """Use Fly's bounded wait endpoint for one concrete Machine generation."""
        machine_id = self._identifier(machine, "Machine")
        timeout = self._policy.readiness_timeout_seconds
        response = self._request(
            "GET",
            f"/v1/apps/{reference.app_name}/machines/{machine_id}/wait"
            f"?state=started&timeout={timeout}",
            expected=(200, 408),
            timeout=self._held_read_timeout(timeout + READINESS_WAIT_MARGIN_SECONDS),
        )
        if response.status_code == 408:
            self._unavailable("Fly Machine readiness timed out")

    def _held_read_timeout(self, seconds: float) -> httpx.Timeout:
        """Return the client's timeouts with a read budget of at least *seconds*.

        Only a call that asks Fly to hold its answer needs this (#2197): the
        connect, write and pool budgets stay the client's, and a client with
        no read limit, or a longer one, keeps it.

        Args:
            seconds: How long the answer may take to arrive.

        Returns:
            The per-request timeout.
        """
        configured = self._client.timeout
        read = configured.read
        return httpx.Timeout(
            connect=configured.connect,
            read=None if read is None else max(read, seconds),
            write=configured.write,
            pool=configured.pool,
        )

    def _public_vault_url(self) -> str:
        """Return the shared public route, or refuse unsafe worker wiring."""
        public = self._policy.routing_public_url
        if public is None:
            self._rejected("public routing URL is not configured")
        return public_vault_url(public)

    def _delete_machine(
        self,
        reference: _AllocationRef,
        machine: Mapping[str, Any],
    ) -> None:
        machine_id = self._identifier(machine, "Machine")
        if machine.get("state") not in {"stopped", "stopping", "destroyed"}:
            self._request(
                "POST",
                f"/v1/apps/{reference.app_name}/machines/{machine_id}/stop",
                expected=(200, 201, 204, _FLY_ABSENT_STATUS),
            )
        self._request(
            "DELETE",
            f"/v1/apps/{reference.app_name}/machines/{machine_id}?force=true",
            expected=(200, 202, 204, _FLY_ABSENT_STATUS),
        )

    def _delete_volume(
        self,
        reference: _AllocationRef,
        volume: Mapping[str, Any],
    ) -> None:
        volume_id = self._identifier(volume, "volume")
        self._request(
            "DELETE",
            f"/v1/apps/{reference.app_name}/volumes/{volume_id}",
            expected=(200, 202, 204, _FLY_ABSENT_STATUS),
        )

    def _matching_machines(self, reference: _AllocationRef) -> list[Mapping[str, Any]]:
        response = self._request(
            "GET",
            f"/v1/apps/{reference.app_name}/machines",
            expected=(200,),
        )
        return [
            machine
            for machine in self._objects(response, "Fly Machine list")
            if self._machine_matches(machine, reference)
        ]

    @staticmethod
    def _machine_matches(
        machine: Mapping[str, Any],
        reference: _AllocationRef,
    ) -> bool:
        config = machine.get("config")
        metadata = config.get("metadata") if isinstance(config, dict) else None
        return machine.get("name") == reference.machine_name or (
            isinstance(metadata, dict)
            and metadata.get("creek_allocation_id") == reference.allocation_id
            and metadata.get("creek_activation_id") == reference.activation_id
        )

    def _matching_volumes(self, reference: _AllocationRef) -> list[Mapping[str, Any]]:
        response = self._request(
            "GET",
            f"/v1/apps/{reference.app_name}/volumes",
            expected=(200,),
        )
        return [
            volume
            for volume in self._objects(response, "Fly volume list")
            if volume.get("name") == reference.volume_name
            and volume.get("state") not in _DELETED_VOLUME_STATES
        ]

    def _app_exists(self, reference: _AllocationRef) -> bool:
        return self._app_by_name(reference.app_name) is not None

    def _app_by_name(self, app_name: str) -> Mapping[str, Any] | None:
        """Return the Fly app object for *app_name*, or None when it is absent."""
        response = self._request(
            "GET",
            f"/v1/apps/{app_name}",
            expected=(200, _FLY_ABSENT_STATUS),
        )
        if response.status_code == _FLY_ABSENT_STATUS:
            return None
        return self._object(response, "Fly app")

    def _request(
        self,
        method: str,
        path: str,
        *,
        expected: Sequence[int],
        payload: Mapping[str, Any] | None = None,
        timeout: httpx.Timeout | None = None,
    ) -> httpx.Response:
        if fly_endpoint_of(method, path) is None:
            # Refused before the token is attached: a call outside the
            # reviewed allowlist never leaves the process (#2212).
            raise ProviderError(
                FailureReason.PROVIDER_REJECTED,
                retryable=False,
                private_detail="Fly endpoint is not allowlisted",
            )
        headers = {"Authorization": f"Bearer {self._credential.token}"}
        budget = httpx.USE_CLIENT_DEFAULT if timeout is None else timeout
        try:
            response = (
                self._client.request(method, path, headers=headers, timeout=budget)
                if payload is None
                else self._client.request(
                    method, path, headers=headers, json=payload, timeout=budget
                )
            )
        except httpx.HTTPError as exc:
            raise ProviderError(
                FailureReason.PROVIDER_UNAVAILABLE,
                retryable=True,
                private_detail=type(exc).__name__,
            ) from None
        if response.status_code not in expected:
            authentication_expired = response.status_code == 401
            retryable = (
                authentication_expired
                or response.status_code == 429
                or (response.status_code >= 500)
            )
            reason = FailureReason.PROVIDER_REJECTED
            if retryable and not authentication_expired:
                reason = FailureReason.PROVIDER_UNAVAILABLE
            raise ProviderError(
                reason,
                retryable=retryable,
                authentication_failed=(
                    response.status_code in _FLY_AUTHENTICATION_STATUSES
                ),
            ) from None
        return response

    def _reference(self, activation_id: str) -> _AllocationRef:
        normalized = activation_id.strip()
        if not normalized:
            raise ValueError("activation_id must not be blank")
        digest = hashlib.sha256(normalized.encode()).hexdigest()
        allocation_id = f"fly-{digest[:_ALLOCATION_DIGEST_LENGTH]}"
        app_name = f"{self._policy.app_prefix}-{digest[:_ALLOCATION_DIGEST_LENGTH]}"
        return _AllocationRef(
            activation_id=normalized,
            allocation_id=allocation_id,
            app_name=app_name,
            volume_name=f"vault_{digest[:_ALLOCATION_DIGEST_LENGTH]}",
            machine_name=f"{allocation_id}-machine",
        )

    @staticmethod
    def _object(response: httpx.Response, label: str) -> Mapping[str, Any]:
        try:
            value = response.json()
        except ValueError:
            FlyProviderDriver._unavailable(f"{label} response was invalid")
        if not isinstance(value, dict):
            FlyProviderDriver._unavailable(f"{label} response was invalid")
        return cast("Mapping[str, Any]", value)

    @staticmethod
    def _objects(response: httpx.Response, label: str) -> list[Mapping[str, Any]]:
        try:
            value = response.json()
        except ValueError:
            FlyProviderDriver._unavailable(f"{label} response was invalid")
        if not isinstance(value, list) or any(
            not isinstance(item, dict) for item in value
        ):
            FlyProviderDriver._unavailable(f"{label} response was invalid")
        return cast("list[Mapping[str, Any]]", value)

    @staticmethod
    def _identifier(resource: Mapping[str, Any], label: str) -> str:
        identifier = resource.get("id")
        if not isinstance(identifier, str) or not identifier:
            FlyProviderDriver._unavailable(f"{label} response omitted its id")
        return identifier

    @staticmethod
    def _only(
        resources: list[Mapping[str, Any]],
        label: str,
    ) -> Mapping[str, Any]:
        if not resources:
            FlyProviderDriver._unavailable(f"{label} is missing")
        if len(resources) != 1:
            FlyProviderDriver._rejected(f"duplicate {label} resources detected")
        return resources[0]

    @staticmethod
    def _unavailable(private_detail: str) -> Never:
        raise ProviderError(
            FailureReason.PROVIDER_UNAVAILABLE,
            retryable=True,
            private_detail=private_detail,
        )

    @staticmethod
    def _rejected(private_detail: str) -> Never:
        raise ProviderError(
            FailureReason.PROVIDER_REJECTED,
            retryable=False,
            private_detail=private_detail,
        )


def _size_gb(value: object) -> int | None:
    """Return a provider size in GB, or None when absent or not an integer."""
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _resource_key(resource: ProviderResource) -> tuple[str, str, str]:
    """Order inventory deterministically by allocation, class, and reference."""
    return (
        resource.provider_allocation_id,
        resource.resource_class.value,
        resource.provider_ref,
    )


def _runtime_drift(
    config: Mapping[str, Any],
    expected: Mapping[str, Any],
) -> list[str]:
    """Return the runtime keys behind policy, naming environment entries."""
    drift: list[str] = []
    for key in _RUNTIME_CONFIG_KEYS:
        observed = config.get(key, _ABSENT)
        wanted = expected.get(key, _ABSENT)
        if observed == wanted:
            continue
        if key == "env" and isinstance(observed, dict) and isinstance(wanted, dict):
            drift.extend(_env_drift(observed, wanted))
        else:
            drift.append(key)
    return drift


def _env_drift(observed: Mapping[str, Any], wanted: Mapping[str, Any]) -> list[str]:
    """Return ``env.<NAME>`` per differing entry; values are never named."""
    names = {
        name
        for name in set(observed) | set(wanted)
        if observed.get(name, _ABSENT) != wanted.get(name, _ABSENT)
    }
    if any(_ENV_NAME_RE.fullmatch(name) is None for name in names):
        return ["env"]
    return [f"env.{name}" for name in sorted(names)]


def _validate_public_route_url(value: str) -> None:
    """Refuse a handoff endpoint that is not an uncredentialed public HTTPS URL."""
    try:
        route = httpx.URL(value)
    except httpx.InvalidURL as exc:
        raise ValueError("Fly routing public URL must be public HTTPS") from exc
    host = route.host
    canonical_host = None if host is None else host.rstrip(".")
    private_name = (
        not canonical_host
        or canonical_host == "localhost"
        or canonical_host.endswith((".internal", ".local", ".localhost"))
    )
    private_ip = False
    if canonical_host is not None:
        try:
            address = ipaddress.ip_address(canonical_host)
        except ValueError:
            pass
        else:
            private_ip = not address.is_global
    if (
        route.scheme != "https"
        or private_name
        or private_ip
        or route.userinfo
        or route.query
        or route.fragment
        or route.path not in {"", "/"}
    ):
        raise ValueError("Fly routing public URL must be public HTTPS")
