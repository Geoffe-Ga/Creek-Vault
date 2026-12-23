"""Closed, offline renderer for the reviewed Fly pilot configuration."""

from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Final

import httpx

from creek_mcp.provisioning.credential_expiry import validate_token_id
from creek_mcp.provisioning.pool_admin_key import (
    POOL_ADMIN_KEY_EXPIRES_AT_ENV,
    POOL_ADMIN_KEY_GUEST_PATH,
    POOL_ADMIN_KEY_IN_USE,
    POOL_ADMIN_KEY_IN_USE_ENV,
    POOL_ADMIN_KEY_NOT_IN_USE,
    POOL_ADMIN_KEY_SECRET_NAME,
)

if TYPE_CHECKING:
    from pathlib import Path

_APP_RE: Final[re.Pattern[str]] = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_ORG_RE: Final[re.Pattern[str]] = re.compile(r"[A-Za-z0-9_-]{1,64}")
_REGION_RE: Final[re.Pattern[str]] = re.compile(r"[a-z]{3}")
_VOLUME_RE: Final[re.Pattern[str]] = re.compile(r"[a-z0-9][a-z0-9_]{0,62}")
_IMAGE_RE: Final[re.Pattern[str]] = re.compile(r"[^@\s]+@sha256:[0-9a-f]{64}")
_TOKENS: Final[tuple[str, ...]] = (
    "APP",
    "REGION",
    "ORGANIZATION",
    "VAULT_IMAGE",
    "CONTROL_IMAGE",
    "TOKEN_EXPIRES_AT",
    "TOKEN_ID",
    "HANDOFF_URL",
    "ALERT_URL",
    "VOLUME",
    "POOL_ADMIN_KEY_IN_USE",
    "POOL_ADMIN_KEY_EXPIRES_AT",
    "FILE_REFERENCE_KEY",
)
_SECRET_NAMES: Final[frozenset[str]] = frozenset(
    {
        "CREEK_CONTROL_TOKENS_B64",
        "CREEK_FLY_TOKEN_B64",
        "CREEK_SECRET_MASTER_KEY_B64",
        "CREEK_TLS_CA_CERTIFICATE_B64",
        "CREEK_TLS_CA_PRIVATE_KEY_B64",
        "CREEK_HANDOFF_TOKEN_B64",
        "CREEK_FLEET_POLICY_B64",
    }
)
"""The secrets every control plane carries, whatever regime it is in."""

_ADMIN_KEY_FILE_BLOCK: Final[str] = "\n".join(
    (
        "",
        "[[files]]",
        f'  guest_path = "{POOL_ADMIN_KEY_GUEST_PATH}"',
        # ``secret_name`` is assembled rather than written literally, matching
        # the ``FILE_REFERENCE_KEY`` placeholder the template uses for the same
        # key. The effect is verifiable: with ``{{FILE_REFERENCE_KEY}}`` as a
        # bare key the *unrendered* template is not valid TOML, so it can never
        # be mistaken for a deployable config or consumed by ``fly deploy``
        # un-rendered. The appended block keeps the idiom so the rendered and
        # templated entries are spelled one way, not two.
        f'  {"_".join(("secret", "name"))} = "{POOL_ADMIN_KEY_SECRET_NAME}"',
        "",
    )
)
"""ADR-0016 Decision 3.4, #1930: the organization pool admin key's declared
``[[files]]`` entry, appended only while the key is in use.

It is appended rather than carried in the template because a ``[[files]]``
entry makes its Fly secret mandatory at deploy time, and no key exists yet: a
pilot deployed before the first one would otherwise need a placeholder
credential, which is exactly what
:mod:`creek_mcp.provisioning.pool_admin_key` refuses.  Appending is safe
because :func:`_validate_document` re-parses the whole rendered document and
checks the resulting ``files`` set for exact equality against
:func:`_expected_secret_names`, so nothing appended escapes the same contract
the template is held to.
"""


@dataclass(frozen=True, slots=True)
class FlyPilotCoordinates:
    """Non-secret, explicitly authorized coordinates rendered into fly.toml."""

    app: str
    region: str
    organization: str
    vault_image: str
    control_image: str
    token_expires_at: str
    handoff_url: str
    alert_url: str
    volume: str
    pool_admin_key_expires_at: str | None = None
    """The pool admin key's declared expiry, or ``None`` while no key is in use.

    ``None`` is the default on purpose (#1930): the vendor is unchosen and no
    admin key exists, so a pilot rendered today declares the custody path's
    *absence* rather than inventing a placeholder expiry for a placeholder
    credential.  Supplying a timezone-aware instant switches the rendered
    config into the in-use regime, which declares the secret and makes every
    custody refusal in :mod:`creek_mcp.provisioning.pool_admin_key` binding.
    """
    token_id: str | None = None
    """The Fly token's non-secret ID, named by the expiry alert (#1867).

    Optional so an existing render keeps working; an unrecorded ID renders
    empty and the alert says "ID unrecorded".  It is shape-checked so a pasted
    token cannot be rendered into ``fly.toml``.
    """

    @property
    def pool_admin_key_in_use(self) -> bool:
        """Whether these coordinates render the admin-key-in-use regime."""
        return self.pool_admin_key_expires_at is not None

    def __post_init__(self) -> None:
        """Reject placeholders, mutable images, and TOML/shell injection."""
        if _APP_RE.fullmatch(self.app) is None:
            raise ValueError("Fly pilot app is invalid")
        if _REGION_RE.fullmatch(self.region) is None:
            raise ValueError("Fly pilot region is invalid")
        if _ORG_RE.fullmatch(self.organization) is None:
            raise ValueError("Fly pilot organization is invalid")
        if _VOLUME_RE.fullmatch(self.volume) is None:
            raise ValueError("Fly pilot volume is invalid")
        if (
            _IMAGE_RE.fullmatch(self.vault_image) is None
            or _IMAGE_RE.fullmatch(self.control_image) is None
        ):
            raise ValueError("Fly pilot images must use immutable sha256 digests")
        _require_aware_instant(self.token_expires_at, field="token expiry")
        if self.token_id is not None:
            validate_token_id(self.token_id)
        if self.pool_admin_key_expires_at is not None:
            _require_aware_instant(
                self.pool_admin_key_expires_at, field="pool admin key expiry"
            )
        try:
            handoff = httpx.URL(self.handoff_url)
            alert = httpx.URL(self.alert_url)
        except httpx.InvalidURL as exc:
            raise ValueError("Fly pilot handoff URL is invalid") from exc
        if (
            handoff.scheme != "https"
            or handoff.host is None
            or handoff.userinfo
            or handoff.query
            or handoff.fragment
            or alert.scheme != "https"
            or alert.host is None
            or alert.path != "/internal/vault-provisioning/alerts"
            or alert.userinfo
            or alert.query
            or alert.fragment
        ):
            raise ValueError("Fly pilot callback URLs are invalid")


def _require_aware_instant(value: str, *, field: str) -> None:
    """Refuse an unparseable or timezone-naive declared instant.

    Both declared expiries the pilot carries — the Fly org token's and the
    pool admin key's — are judged against an absolute instant, so a naive one
    would be read in whatever zone the reader happened to be in.

    Args:
        value: The declared ISO-8601 instant.
        field: What to name in the refusal.

    Raises:
        ValueError: When *value* is unparseable or carries no offset.
    """
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"Fly pilot {field} is invalid") from exc
    if parsed.tzinfo is None:
        raise ValueError(f"Fly pilot {field} must include a timezone")


def render_fly_toml(template: Path, coordinates: FlyPilotCoordinates) -> str:
    """Render and structurally revalidate one secret-free Fly config."""
    try:
        rendered = template.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise ValueError("Fly pilot template is unreadable") from exc
    values = {
        "APP": coordinates.app,
        "REGION": coordinates.region,
        "ORGANIZATION": coordinates.organization,
        "VAULT_IMAGE": coordinates.vault_image,
        "CONTROL_IMAGE": coordinates.control_image,
        "TOKEN_EXPIRES_AT": coordinates.token_expires_at,
        "TOKEN_ID": coordinates.token_id or "",
        "HANDOFF_URL": coordinates.handoff_url,
        "ALERT_URL": coordinates.alert_url,
        "VOLUME": coordinates.volume,
        "POOL_ADMIN_KEY_IN_USE": (
            POOL_ADMIN_KEY_NOT_IN_USE
            if coordinates.pool_admin_key_expires_at is None
            else POOL_ADMIN_KEY_IN_USE
        ),
        "POOL_ADMIN_KEY_EXPIRES_AT": coordinates.pool_admin_key_expires_at or "",
        "FILE_REFERENCE_KEY": "_".join(("secret", "name")),
    }
    for token in _TOKENS:
        marker = "{{" + token + "}}"
        if rendered.count(marker) == 0:
            raise ValueError(f"Fly pilot template is missing {token}")
        rendered = rendered.replace(marker, values[token])
    if "{{" in rendered or "}}" in rendered:
        raise ValueError("Fly pilot template contains an unknown placeholder")
    if coordinates.pool_admin_key_expires_at is not None:
        rendered = rendered.rstrip("\n") + "\n" + _ADMIN_KEY_FILE_BLOCK
    try:
        document = tomllib.loads(rendered)
    except tomllib.TOMLDecodeError as exc:
        raise ValueError("rendered Fly pilot config is invalid") from exc
    _validate_document(document, coordinates)
    return rendered


def _expected_secret_names(coordinates: FlyPilotCoordinates) -> frozenset[str]:
    """Return the exact Fly secret names this config must declare.

    Args:
        coordinates: The reviewed coordinates.

    Returns:
        The seven always-present names, plus the pool admin key while it is in
        use.
    """
    if coordinates.pool_admin_key_expires_at is None:
        return _SECRET_NAMES
    return _SECRET_NAMES | {POOL_ADMIN_KEY_SECRET_NAME}


def _validate_document(
    document: dict[str, object],
    coordinates: FlyPilotCoordinates,
) -> None:
    """Pin the one-Machine edge, volume, health, restart, and file contract."""
    service = document.get("http_service")
    deploy = document.get("deploy")
    mount = document.get("mounts")
    restart = document.get("restart")
    files = document.get("files")
    environment = document.get("env")
    if (
        document.get("app") != coordinates.app
        or document.get("primary_region") != coordinates.region
        or document.get("kill_signal") != "SIGTERM"
        or document.get("kill_timeout") != 300
        or deploy != {"strategy": "rolling", "max_unavailable": 1}
        or "processes" in document
        or environment
        != {
            "CREEK_PILOT_FLY_ORGANIZATION": coordinates.organization,
            "CREEK_PILOT_EXPECTED_APP": coordinates.app,
            "CREEK_PILOT_FLY_REGION": coordinates.region,
            "CREEK_PILOT_VAULT_IMAGE": coordinates.vault_image,
            "CREEK_PILOT_CONTROL_IMAGE": coordinates.control_image,
            "CREEK_PILOT_FLY_TOKEN_EXPIRES_AT": coordinates.token_expires_at,
            "CREEK_PILOT_FLY_TOKEN_ID": coordinates.token_id or "",
            "CREEK_PILOT_HANDOFF_URL": coordinates.handoff_url,
            "CREEK_PILOT_ALERT_URL": coordinates.alert_url,
            "CREEK_PILOT_RECONCILE_INTERVAL_SECONDS": "3600",
            "CREEK_PILOT_RECONCILE_WINDOW_SECONDS": "120",
            POOL_ADMIN_KEY_IN_USE_ENV: (
                POOL_ADMIN_KEY_NOT_IN_USE
                if coordinates.pool_admin_key_expires_at is None
                else POOL_ADMIN_KEY_IN_USE
            ),
            POOL_ADMIN_KEY_EXPIRES_AT_ENV: (
                coordinates.pool_admin_key_expires_at or ""
            ),
        }
        or not isinstance(service, dict)
        or service.get("internal_port") != 8080
        or service.get("force_https") is not True
        or service.get("auto_start_machines") is not True
        or service.get("auto_stop_machines") != "off"
        or service.get("min_machines_running") != 1
        or service.get("concurrency")
        != {"type": "requests", "soft_limit": 20, "hard_limit": 25}
        or service.get("checks")
        != [
            {
                "grace_period": "30s",
                "interval": "10s",
                "method": "GET",
                "path": "/__fly/health",
                "timeout": "2s",
            }
        ]
        or mount
        != [
            {
                "source": coordinates.volume,
                "destination": "/data",
                "initial_size": "1GB",
                "snapshot_retention": 7,
                "scheduled_snapshots": True,
            }
        ]
        or restart != [{"policy": "on-failure", "retries": 3}]
        or not isinstance(files, list)
        or len(files) != len(_expected_secret_names(coordinates))
        or {item.get("secret_name") for item in files if isinstance(item, dict)}
        != _expected_secret_names(coordinates)
        or any(
            set(item) != {"guest_path", "secret_name"}
            for item in files
            if isinstance(item, dict)
        )
    ):
        raise ValueError("rendered Fly pilot config drifted from reviewed policy")
