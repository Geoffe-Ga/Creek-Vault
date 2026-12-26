"""``POST /v1/completion-checks`` — parse, delegate, project (#2392).

The model, its tier routing and the writer's own key are the letter's: one
factory, one consent gate and one per-account cap. This adapter admits the tier,
runs the check off the event loop and maps each outcome onto one closed answer.
Nothing of the entry, the candidates or the quotes reaches a log.
"""

from __future__ import annotations

from functools import partial
from typing import TYPE_CHECKING

from pydantic import ValidationError

from creek.classify.llm.providers import (
    ProviderRateLimitError,
    RequestKeyRejectedError,
)
from creek.classify.llm.request_key import InvalidRequestKeyError
from creek.models import PrivacyTier
from creek_mcp.api.completion_checks import (
    CompletionCheckRequest,
    CompletionCheckResponse,
)
from creek_mcp.api.models import ErrorCode
from creek_mcp.audit import MCPAuditLog
from creek_mcp.completion_checks import (
    CompletionCheckUnavailableError,
    CompletionPromptError,
    check_completions,
)
from creek_mcp.httpapi.context import context_of
from creek_mcp.httpapi.errors import HTTP_OK, error_response, json_response
from creek_mcp.httpapi.generation import generate_off_loop
from creek_mcp.httpapi.vault import configured_vault, request_key_of
from creek_mcp.provenance import InferenceProvenance
from creek_mcp.tier_ceiling import tier_allowed
from creek_mcp.tools.handshake import vault_available

if TYPE_CHECKING:
    from pathlib import Path

    from starlette.requests import Request
    from starlette.responses import Response

    from creek.classify.llm.request_key import RequestKey
    from creek_mcp.completion_checks import CompletionCheck
    from creek_mcp.httpapi.context import RequestContext
    from creek_mcp.tools.letter import LetterLLMFactory

_REFUSALS: dict[type[Exception], ErrorCode] = {
    ProviderRateLimitError: ErrorCode.RATE_LIMITED,
    RequestKeyRejectedError: ErrorCode.REQUEST_KEY_REJECTED,
    CompletionPromptError: ErrorCode.INVALID_REQUEST,
    CompletionCheckUnavailableError: ErrorCode.TEMPORARILY_UNAVAILABLE,
}
"""The wire code for each way a check does not happen."""


def _refusal_code(refusal: Exception) -> ErrorCode:
    """Return the wire code of *refusal*, a more specific one's parent included."""
    return next(code for kind, code in _REFUSALS.items() if isinstance(refusal, kind))


def _factory(
    vault: Path, request_key: RequestKey | None, provenance: InferenceProvenance
) -> LetterLLMFactory:
    """Reuse letters' generation router, model pin, pool caps and consent gate."""
    from creek_mcp.server import _build_letter_llm_factory

    return _build_letter_llm_factory(vault, request_key, provenance)


def _check(
    request: Request,
    parsed: CompletionCheckRequest,
    context: RequestContext,
    request_key: RequestKey | None,
    provenance: InferenceProvenance,
) -> CompletionCheck | None:
    """Audit and run one check, or ``None`` when there is no scaffolded vault."""
    vault = configured_vault(request)
    if vault is None or not vault_available(vault):
        return None
    MCPAuditLog(vault).append(
        tool="creek.completions.check",
        args={"candidate_count": len(parsed.candidates)},
        tier_ceiling=context.ceiling,
        consumer=context.consumer,
    )
    return check_completions(
        request=parsed,
        ceiling=context.ceiling,
        build_factory=request.app.state.letter_llm_factory
        or partial(_factory, vault, request_key, provenance),
    )


async def handle_completion_checks(request: Request) -> Response:
    """Say which of the caller's habits and practices the entry says were done."""
    context = context_of(request.scope)
    try:
        parsed = CompletionCheckRequest.model_validate(await request.json())
        request_key = request_key_of(request)
    except (
        InvalidRequestKeyError,
        ValidationError,
        ValueError,
        UnicodeDecodeError,
    ):
        return error_response(ErrorCode.INVALID_REQUEST, context)
    if not tier_allowed(PrivacyTier(parsed.tier), context.ceiling):
        return error_response(ErrorCode.PRIVACY_REFUSED, context)
    provenance = InferenceProvenance()
    try:
        outcome = await generate_off_loop(
            context, _check, request, parsed, context, request_key, provenance
        )
    except tuple(_REFUSALS) as refusal:
        return error_response(_refusal_code(refusal), context)
    except OSError:
        return error_response(ErrorCode.TEMPORARILY_UNAVAILABLE, context)
    if outcome is None:
        return error_response(ErrorCode.UNAVAILABLE, context)
    payload = CompletionCheckResponse(
        status="checked" if outcome.checked else "not_checked",
        hits=list(outcome.hits),
        inference_source=provenance.source if outcome.checked else None,
    )
    return json_response(payload.model_dump(mode="json", exclude_none=True), HTTP_OK)
