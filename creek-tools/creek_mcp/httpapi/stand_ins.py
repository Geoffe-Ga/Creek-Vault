"""``POST /v1/stand-ins/reset``: the owner's stand-in reset over ``/v1`` (#2163).

Adapts :func:`creek.vault.stand_in_reset.reset_stand_ins`, the same body
``creek reset-stand-ins`` runs. A managed vault has no operator shell, so this
is how its owner clears what the removed keyword and rules stand-ins wrote.

* **Owner only.** The reset counts and changes notes at every tier, so it
  answers only the vault's sole configured consumer — the ``/v1/export`` rule
  — and anyone else gets ``privacy_refused`` before the vault is read.
* **Dry run first.** ``dry_run`` is required: the caller previews with
  ``true`` and applies with ``false``.
* **Busy is transient.** The reset holds the content-mutation lock; meeting
  another writer is ``temporarily_unavailable``, nothing changed, retry.
* **Voice profiles from 0.68 (#2607).** A caller whose minor predates the
  ``voice-profiles`` category cannot be told of it, so its reset neither counts
  nor clears one: a preview never leaves out what applying would remove.
* **Counts only.** The body is one ``{category, cleared, unverified}`` per
  category. The audit records ``dry_run`` and nothing else.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

from pydantic import ValidationError

from creek.vault.mutations import ContentMutationBusyError
from creek.vault.stand_in_reset import StandInReport, reset_stand_ins
from creek_mcp.api.models import (
    OK_STATUS,
    STAND_IN_VOICE_PROFILES_SINCE_MINOR,
    ErrorCode,
    StandInCategoryCount,
    StandInCategoryName,
    StandInResetRequest,
    StandInResetResponse,
)
from creek_mcp.audit import MCPAuditLog
from creek_mcp.httpapi.context import context_of
from creek_mcp.httpapi.deadline import write_off_loop
from creek_mcp.httpapi.errors import HTTP_OK, error_response, json_response
from creek_mcp.httpapi.generation import declared_minor_at_least
from creek_mcp.httpapi.vault import configured_vault
from creek_mcp.tools.handshake import vault_available

if TYPE_CHECKING:
    from pathlib import Path

    from starlette.requests import Request
    from starlette.responses import Response

    from creek_mcp.httpapi.context import RequestContext

AUDIT_TOOL: Final[str] = "creek.stand_ins.reset"
"""The audit name of one reset request."""


async def _parsed(request: Request) -> StandInResetRequest | None:
    """Return the validated body, or ``None`` for any malformed one."""
    try:
        return StandInResetRequest.model_validate(await request.json())
    except (ValidationError, ValueError, UnicodeDecodeError):
        return None


def _response(report: StandInReport) -> StandInResetResponse:
    """Project a reset report onto the wire."""
    return StandInResetResponse(
        status=OK_STATUS,
        dry_run=report.dry_run,
        categories=[
            StandInCategoryCount(
                category=StandInCategoryName(category.value),
                cleared=count.cleared,
                unverified=count.unverified,
            )
            for category, count in report.counts.items()
        ],
    )


def _reset(
    vault: Path, context: RequestContext, dry_run: bool, voice_profiles: bool
) -> StandInResetResponse | ErrorCode:
    """Audit, then run the reset in a worker thread.

    Args:
        vault: The vault, already probed.
        context: The request's context.
        dry_run: Count only when ``True``.
        voice_profiles: Whether the caller's minor names that category.

    Returns:
        The response, or the error code to answer with.
    """
    MCPAuditLog(vault).append(
        tool=AUDIT_TOOL,
        args={"dry_run": dry_run},
        tier_ceiling=context.ceiling,
        consumer=context.consumer,
    )
    try:
        report = reset_stand_ins(vault, dry_run=dry_run, voice_profiles=voice_profiles)
    except ContentMutationBusyError:
        return ErrorCode.TEMPORARILY_UNAVAILABLE
    except (OSError, ValueError):
        return ErrorCode.UNAVAILABLE
    return _response(report)


async def handle_stand_in_reset(request: Request) -> Response:
    """Preview or apply the owner's stand-in reset and report its counts."""
    context = context_of(request.scope)
    parsed = await _parsed(request)
    if parsed is None:
        return error_response(ErrorCode.INVALID_REQUEST, context)
    configured: frozenset[str] = request.app.state.consumer_ids
    if configured != frozenset({context.consumer}):
        return error_response(ErrorCode.PRIVACY_REFUSED, context)
    vault = configured_vault(request)
    if vault is None or not vault_available(vault):
        return error_response(ErrorCode.UNAVAILABLE, context)
    result = await write_off_loop(
        _reset,
        vault,
        context,
        parsed.dry_run,
        declared_minor_at_least(request, STAND_IN_VOICE_PROFILES_SINCE_MINOR),
    )
    if isinstance(result, ErrorCode):
        return error_response(result, context)
    return json_response(result.model_dump(mode="json"), HTTP_OK)
