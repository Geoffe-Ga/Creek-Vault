"""``GET /v1/pipeline/status`` — what Creek has done with the caller's uploads (#2124).

The read behind adepthood's "Your vault" dashboard (adepthood#3775): every
scaffolded ontology folder with its note count, freshness and writer (or why it
has none), the caller's most recent uploads with the stages each has been
through, and the caller's durable pipeline jobs. :mod:`creek_mcp.pipeline_status`
builds the body and states its sources, cache and ceiling rules; this module
only validates the query, resolves the vault off the event loop and renders.

**Read-only.** No stage is triggered, nothing is audited, no job record is
recovered, no index is repaired. A poll every few seconds must not be a
writer.

**Totals are a 0.37 field (#2147).** ``totals`` is counted and sent only to a
caller declaring :data:`~creek_mcp.api.models.PIPELINE_TOTALS_SINCE_MINOR` or
later. An earlier minor vendored a closed schema without the key, so its body
is the one its minor published, byte for byte.

**Voice jobs are 0.62 rows (#2359).** ``jobs`` lists a voice job only for a
caller declaring :data:`~creek_mcp.api.models.PIPELINE_VOICE_JOBS_SINCE_MINOR`
or later. An earlier minor's closed ``kind`` cannot name one, so its voice jobs
are left out before the list is capped, never relabelled.

**The command-line mark is a 0.68 key (#2611).** A folder only a ``creek``
command fills carries ``command_line_only``, for a caller declaring
:data:`~creek_mcp.api.models.PIPELINE_COMMAND_LINE_ONLY_SINCE_MINOR` or later.
An earlier minor's folder rows keep the keys they always had.

**A job's ``failure_code`` follows the caller's minor (#2152).** A ``jobs``
row is served a code only when the caller's declared minor published it; an
earlier minor's closed vocabulary lacks ``inference_unavailable``, so it reads
the ``null`` it always did.

**An unavailable vault is said out loud.** No vault, an unreadable one, or a
scaffolded folder that cannot be listed mid-read is ``503 unavailable`` —
never a short ``200`` a dashboard would draw as "empty".
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, NamedTuple

from pydantic import ValidationError

from creek_mcp import pipeline_status
from creek_mcp.api.models import (
    PIPELINE_COMMAND_LINE_ONLY_SINCE_MINOR,
    PIPELINE_STATUS_MAX_LIMIT,
    PIPELINE_TOTALS_SINCE_MINOR,
    PIPELINE_VOICE_JOBS_SINCE_MINOR,
    ErrorCode,
    JobFailureCode,
    PipelineStatusQuery,
)
from creek_mcp.httpapi.context import context_of
from creek_mcp.httpapi.deadline import read_off_loop
from creek_mcp.httpapi.errors import HTTP_OK, error_response, json_response
from creek_mcp.httpapi.generation import (
    declared_minor_at_least,
    served_job_failure_code,
)
from creek_mcp.httpapi.vault import configured_vault
from creek_mcp.tools.handshake import vault_available

if TYPE_CHECKING:
    from starlette.requests import Request
    from starlette.responses import Response

    from creek_mcp.api.models import PipelineStatusResponse
    from creek_mcp.httpapi.context import RequestContext
    from creek_mcp.httpapi.job_runtime import JobRuntime


class _DeclaredShape(NamedTuple):
    """Which later additions to the body this caller's declared minor published.

    Attributes:
        totals: The ``totals`` block (contract 0.37).
        voice_jobs: Voice jobs among ``jobs`` (contract 0.62).
    """

    totals: bool
    voice_jobs: bool


def _declared_shape(request: Request) -> _DeclaredShape:
    """Read *request*'s declared minor into the additions it may be served."""
    return _DeclaredShape(
        totals=declared_minor_at_least(request, PIPELINE_TOTALS_SINCE_MINOR),
        voice_jobs=declared_minor_at_least(request, PIPELINE_VOICE_JOBS_SINCE_MINOR),
    )


def _parsed_query(request: Request) -> PipelineStatusQuery | None:
    """Return the validated query string, or ``None`` when it is not admissible.

    A repeated parameter is refused rather than resolved, as on
    ``GET /v1/agent-activity``.

    Args:
        request: The request in flight.

    Returns:
        The validated query, or ``None``.
    """
    items = request.query_params.multi_items()
    names = [name for name, _value in items]
    if len(names) != len(set(names)):
        return None
    try:
        return PipelineStatusQuery.model_validate(dict(items))
    except ValidationError:
        return None


def _read(
    request: Request,
    context: RequestContext,
    limit: int,
    active_job_ids: frozenset[str],
    declared: _DeclaredShape,
    resume_pending: bool,
) -> PipelineStatusResponse | None:
    """Resolve the vault and build the body, off the event loop.

    Args:
        request: The request in flight, which names the vault to resolve.
        context: The request's context: the caller and its admitted ceiling.
        limit: The clamped document limit.
        active_job_ids: The job ids this process is executing, snapshotted on
            the event loop.
        declared: What the caller's minor can describe.
        resume_pending: Whether the start-up job resume (#2203) is still to
            run, snapshotted on the event loop with *active_job_ids*.

    Returns:
        The body, or ``None`` when there is no readable vault.
    """
    vault = configured_vault(request)
    if vault is None or not vault_available(vault):
        return None
    runtime: JobRuntime = request.app.state.pipeline_jobs
    try:
        return pipeline_status.build_status(
            vault,
            consumer=context.consumer,
            ceiling=context.ceiling,
            limit=limit,
            worker_id=runtime.worker_id,
            active_job_ids=active_job_ids,
            with_totals=declared.totals,
            with_voice_jobs=declared.voice_jobs,
            resume_pending=resume_pending,
        )
    except OSError:
        return None


def _dumped(body: PipelineStatusResponse, request: Request) -> dict[str, Any]:
    """Serialise the body for this caller's minor.

    Drops ``totals`` when it was withheld and ``command_line_only`` from every
    folder row without one, or from all of them when the caller's minor predates
    the key. Serves each job's ``failure_code`` only when the caller's minor
    published that code.

    ``totals`` is ``None`` exactly when the caller's minor predates it. That
    caller's closed schema has no such key, so the key is removed rather than
    sent ``null``. The other nullable fields (``last_written_at``, ``writer``)
    are published as nullable and stay, which is why this is not
    ``exclude_none``.

    Args:
        body: The built response.
        request: The request in flight, naming the caller's declared minor.

    Returns:
        The JSON-ready mapping.
    """
    data = body.model_dump(mode="json")
    if data["totals"] is None:
        del data["totals"]
    marks = declared_minor_at_least(request, PIPELINE_COMMAND_LINE_ONLY_SINCE_MINOR)
    for folder in data["folders"]:
        if not marks or folder["command_line_only"] is None:
            del folder["command_line_only"]
    for job in data["jobs"]:
        stored = job["failure_code"]
        served = served_job_failure_code(
            request, None if stored is None else JobFailureCode(stored)
        )
        job["failure_code"] = None if served is None else served.value
    return data


async def handle_pipeline_status(request: Request) -> Response:
    """Return per-folder counts, per-document stage trails and recent jobs.

    Args:
        request: The request in flight.

    Returns:
        The published body, with ``totals`` and voice jobs only for a caller
        whose minor published them;
        ``invalid_request`` for a query the schema does not admit;
        ``unavailable`` when the vault cannot be read.
    """
    context = context_of(request.scope)
    query = _parsed_query(request)
    if query is None:
        return error_response(ErrorCode.INVALID_REQUEST, context)
    runtime: JobRuntime = request.app.state.pipeline_jobs
    active_job_ids = frozenset(runtime.active_job_ids)
    resume_pending = runtime.resume_pending
    limit = min(query.limit, PIPELINE_STATUS_MAX_LIMIT)
    body = await read_off_loop(
        _read,
        request,
        context,
        limit,
        active_job_ids,
        _declared_shape(request),
        resume_pending,
    )
    if body is None:
        return error_response(ErrorCode.UNAVAILABLE, context)
    return json_response(_dumped(body, request), HTTP_OK)
