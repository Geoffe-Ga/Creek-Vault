"""``POST /v1/upload-bundles`` — parse, delegate, project (#2309).

The bundle twin of :mod:`creek_mcp.httpapi.upload`, built to its three rules:
validate what arrived, hand it to
:func:`creek_mcp.tools.upload_bundle.upload_bundle_tool`, and project the
return onto :class:`~creek_mcp.api.models.UploadBundleResponse`. There is no
staging, ingest, privacy or audit logic here: each member runs through the
same tool path a lone ``POST /v1/uploads`` takes, and its refusal is named by
the same :func:`~creek_mcp.httpapi.upload.upload_refusal_code`, so a member is
answered the code a lone upload of it would have been.

Two reasons are this route's own, both caller errors and so
``invalid_request``: a member list the tool will not accept, and a ZIP whose
entries are not exactly the declared paths. A member that would leave the
single-document path on ``/v1/uploads`` — an export archive, a loose export
``.json``, a Substack manifest — is answered ``unsupported_source`` for that
member alone: a bundle carries loose documents, and those are not.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Final

from pydantic import ValidationError

from creek_mcp.api.models import (
    OK_STATUS,
    ErrorCode,
    UploadBundleMemberResult,
    UploadBundleOutcome,
    UploadBundleRequest,
    UploadBundleResponse,
    WireTierCeiling,
)
from creek_mcp.httpapi.context import context_of
from creek_mcp.httpapi.deadline import write_off_loop
from creek_mcp.httpapi.errors import HTTP_OK, error_response, json_response
from creek_mcp.httpapi.journal import admissible_external_id
from creek_mcp.httpapi.memory_headroom import memory_headroom_low
from creek_mcp.httpapi.upload import upload_refusal_code
from creek_mcp.httpapi.vault import configured_vault
from creek_mcp.tools.upload import NOT_A_LOOSE_DOCUMENT_REASON
from creek_mcp.tools.upload_bundle import (
    BUNDLE_MEMBERS_REASON,
    BUNDLE_MISMATCH_REASON,
    OUTCOME_REFUSED,
    upload_bundle_tool,
)

if TYPE_CHECKING:
    from starlette.requests import Request
    from starlette.responses import Response

    from creek_mcp.httpapi.context import RequestContext

_BUNDLE_REASONS: Final[dict[str, ErrorCode]] = {
    BUNDLE_MEMBERS_REASON: ErrorCode.INVALID_REQUEST,
    BUNDLE_MISMATCH_REASON: ErrorCode.INVALID_REQUEST,
    NOT_A_LOOSE_DOCUMENT_REASON: ErrorCode.UNSUPPORTED_SOURCE,
}
"""This route's own reasons, matched by exact equality on imported constants."""


def bundle_refusal_code(reason: str) -> ErrorCode:
    """Return the wire code for a bundle or member refusal reason.

    The bundle's own reasons first, then everything a lone upload can be
    refused with, through the upload route's own total mapping — which fails
    closed to ``internal_error``.

    Args:
        reason: A tool refusal reason.

    Returns:
        The published :class:`~creek_mcp.api.models.ErrorCode`.
    """
    return _BUNDLE_REASONS.get(reason) or upload_refusal_code(reason)


async def _parsed_body(request: Request) -> UploadBundleRequest | None:
    """Return the validated request body, or ``None`` when it does not validate.

    Args:
        request: The request in flight.

    Returns:
        The parsed model, or ``None``.
    """
    try:
        raw = await request.json()
        return UploadBundleRequest.model_validate(raw)
    except (ValidationError, ValueError, UnicodeDecodeError):
        return None


def _upload_bundle(
    request: Request, parsed: UploadBundleRequest, context: RequestContext
) -> dict[str, Any] | None:
    """Resolve the vault and run the bundle tool, both off the event loop.

    Args:
        request: The request in flight.
        parsed: The validated body.
        context: The request's context: the admitted ceiling and consumer.

    Returns:
        The tool's return, or ``None`` when there is no readable vault.
    """
    vault = configured_vault(request)
    if vault is None:
        return None
    return upload_bundle_tool(
        vault_path=vault,
        content_base64=parsed.content_base64,
        members=[(member.path, member.external_id) for member in parsed.members],
        tier=parsed.tier.value,
        timestamp=parsed.timestamp,
        privacy_tier_ceiling=context.ceiling,
        consumer=context.consumer,
    )


def _member_row(row: dict[str, Any]) -> UploadBundleMemberResult:
    """Project one tool member row onto the wire, naming a refusal by code.

    Args:
        row: One of the tool's ``members`` rows.

    Returns:
        The wire row. A refusal's reason never crosses; only its code does.
    """
    refused = row["outcome"] == OUTCOME_REFUSED
    return UploadBundleMemberResult(
        path=str(row["path"]),
        external_id=str(row["external_id"]),
        outcome=UploadBundleOutcome(row["outcome"]),
        fragment_id=row.get("fragment_id"),
        affected_fragment_ids=row.get("affected_fragment_ids"),
        code=bundle_refusal_code(str(row["reason"])) if refused else None,
    )


def _render(result: dict[str, Any], context: RequestContext) -> Response:
    """Project the tool's return onto the published response, or a refusal.

    Args:
        result: The tool's return.
        context: The request's context.

    Returns:
        The ``200`` :class:`~creek_mcp.api.models.UploadBundleResponse`, the
        whole-bundle refusal, or ``internal_error`` for a return the contract
        cannot describe.
    """
    if result.get("status") != OK_STATUS:
        return error_response(
            bundle_refusal_code(str(result.get("reason", ""))), context
        )
    try:
        payload = UploadBundleResponse(
            status=OK_STATUS,
            tier_ceiling=WireTierCeiling(result["tier_ceiling"]),
            members=[_member_row(row) for row in result["members"]],
        )
    except (ValidationError, ValueError, KeyError, TypeError):
        return error_response(ErrorCode.INTERNAL_ERROR, context)
    return json_response(payload.model_dump(mode="json", exclude_none=True), HTTP_OK)


async def handle_upload_bundle(request: Request) -> Response:
    """Ingest one bundle of loose documents, each as a lone upload would be.

    Args:
        request: The request in flight.

    Returns:
        The published response or refusal.
    """
    context = context_of(request.scope)
    if memory_headroom_low():
        return error_response(ErrorCode.TEMPORARILY_UNAVAILABLE, context)
    parsed = await _parsed_body(request)
    if parsed is None or not all(
        admissible_external_id(member.external_id) for member in parsed.members
    ):
        return error_response(ErrorCode.INVALID_REQUEST, context)
    result = await write_off_loop(_upload_bundle, request, parsed, context)
    if result is None:
        return error_response(ErrorCode.UNAVAILABLE, context)
    return _render(result, context)
