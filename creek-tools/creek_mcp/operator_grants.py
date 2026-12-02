"""Operator grants: the one sanctioned way an operator reads a vault (#2213).

Epic adepthood#3885 rules out standing operator access to a managed vault. When
an operator legitimately needs to read one — support the writer asked for, a
security incident, recovering the owner's data — Adepthood's break-glass flow
mints an access token under the same issuer and verifier as an agent's, and the
vault recognises it by a reserved ``client_id`` prefix:

* ``client_id`` is ``operator-grant:<grant id>``, the id one to 64 of
  ``[A-Za-z0-9_-]``;
* a ``reason`` claim from the closed set :class:`OperatorGrantReason`;
* a lifetime (``exp - iat``) of at most :data:`MAX_OPERATOR_GRANT_SECONDS`;
* the read profile and nothing else: ``scope`` is exactly ``vault:read``;
* a revocation check configured on the verifier, so the owner can end it.

A token carrying the prefix without every one of those is refused, as is any
static consumer configured under the prefix, so nothing else the vault accepts
can look like a grant. Every call under a grant is audited under the grant's
``client_id`` and written to the access log (:mod:`creek_mcp.access_log`) with
the reason, so it can never look like the app's own traffic.

What this does not do: it does not remove a shell's ability to read the volume.
It makes this the only way in the software offers.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Final

from creek_mcp.api.models import AccessLogOperatorReason
from creek_mcp.policy import Grant

if TYPE_CHECKING:
    from collections.abc import Mapping

OPERATOR_GRANT_PREFIX: Final[str] = "operator-grant:"
"""The reserved ``client_id`` prefix only an operator grant may carry."""

OPERATOR_REASON_CLAIM: Final[str] = "reason"
"""The JWT claim naming why the grant was opened."""

MAX_OPERATOR_GRANT_SECONDS: Final[int] = 24 * 60 * 60
"""The longest a grant may live, issue to expiry: 24 hours."""

OPERATOR_GRANT_SCOPES: Final[tuple[str, ...]] = (Grant.READ.value,)
"""The one scope a grant carries: the read profile, nothing else."""

_GRANT_ID: Final[re.Pattern[str]] = re.compile(r"[A-Za-z0-9_-]{1,64}")
"""What may follow the prefix: an opaque grant id."""


OperatorGrantReason = AccessLogOperatorReason
"""Why a grant was opened: the closed set published on the access-log row."""


_REASONS: Final[frozenset[str]] = frozenset(
    reason.value for reason in OperatorGrantReason
)


def claims_operator_grant(client_id: str) -> bool:
    """Return whether *client_id* claims the reserved operator-grant prefix.

    Args:
        client_id: A credential's identity.

    Returns:
        ``True`` when it starts with :data:`OPERATOR_GRANT_PREFIX`.
    """
    return client_id.startswith(OPERATOR_GRANT_PREFIX)


def _integer(value: object) -> int | None:
    """Return *value* when it is an integer (never a boolean), else ``None``."""
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _lifetime(claims: Mapping[str, object]) -> int | None:
    """Return ``exp - iat`` when both are integers, else ``None``."""
    issued = _integer(claims.get("iat"))
    expires = _integer(claims.get("exp"))
    if issued is None or expires is None:
        return None
    return expires - issued


def operator_grant_reason(
    client_id: str, claims: Mapping[str, object]
) -> OperatorGrantReason | None:
    """Return the grant's reason when *client_id* names a valid grant, else ``None``.

    Args:
        client_id: The verified ``client_id``; it carries the prefix.
        claims: The verified claims.

    Returns:
        The reason, or ``None`` when the id, the reason, the lifetime or the
        ``scope`` claim are not exactly what a grant must carry. The scope is
        read from the raw claim, so a grant naming any scope beside
        ``vault:read`` — known here or not — is refused rather than trimmed.
    """
    if _GRANT_ID.fullmatch(client_id.removeprefix(OPERATOR_GRANT_PREFIX)) is None:
        return None
    reason = claims.get(OPERATOR_REASON_CLAIM)
    if not isinstance(reason, str) or reason not in _REASONS:
        return None
    lifetime = _lifetime(claims)
    if lifetime is None or not 0 < lifetime <= MAX_OPERATOR_GRANT_SECONDS:
        return None
    scope = claims.get("scope")
    if not isinstance(scope, str) or tuple(scope.split()) != OPERATOR_GRANT_SCOPES:
        return None
    return OperatorGrantReason(reason)
