"""``POST /v1/classifications`` and ``POST /v1/links`` — the DoD routes (#1570).

Built to the same three rules as :mod:`creek_mcp.httpapi.drive` and
:mod:`creek_mcp.httpapi.upload`: validate what arrived, hand it to the
**existing** tool, project that tool's return onto the published wire model.
There is no classification logic here, no linking logic, no resume logic and no
audit call of its own — :func:`creek_mcp.tools.classify.classify_tool` and
:func:`creek_mcp.tools.link.link_tool` already own all of it, including the
audit append, and a route that reached ``run_classify`` directly would lose that
while still answering plausibly.

**Why this is the tightening surface, not a widening one.** The obvious reading
of "a remote caller may trigger a whole-vault pass" is that it needs a tighter
gate than the read routes. It needs the opposite.
:data:`creek_mcp.tier_ceiling._TIER_RANK` ranks ``unclassified`` *equal to*
``personal``, so an unclassified, network-seeded corpus is already inside a
``personal`` consumer's reach; the tier pass is escalate-only, so the only
direction a classification can move a fragment is *out* of that reach. Refusing
to run under a ``personal`` ceiling would preserve an exposure rather than
prevent one.

**What makes running the whole vault safe is the response shape.** Both models
are counts, a method name and a status — no fragment id, no path, no title, no
excerpt, and not even the engine's own error strings, which interpolate file
paths and are collapsed into one boolean. The pass reads material above the
caller's ceiling on the host and reports nothing whatsoever about it.

**Long methods are durable jobs (#1605).** ``llm`` classification — the only
classification method since #2156, so that route is never synchronous — and the
unbounded O(n²) ``embeddings`` linker — and, from contract 0.55 (#2192), the
``eddies`` and ``threads`` linkers — persist a consumer-bound record before
answering ``202``. A detached worker calls the same tools as the synchronous
link path and atomically advances that record through ``queued``, ``running``
and a terminal state. ``GET /v1/jobs/{job_id}`` projects it back through the
same counts-only response models. It never publishes the private execution
fields (``consumer``, ceiling, worker id) or the tool's error text.

Admission is bounded to one active detached pipeline job per authenticated
consumer. A second long-method request receives the contract's static
``unavailable`` response until the accepted worker completes, preventing a
caller from turning cheap ``202`` requests into unbounded full-vault work.

The declared ceiling limits one thing: a fragment *recorded* above it is not
sent to an off-device classifier (#1748). ``unclassified`` content still is, so
the argument above holds: nothing is left unclassified and in reach that a
classification would have moved.

The LLM path preserves the existing egress boundary rather than inventing one:
``classify_tool`` reaches ``ModelRouter._enforce_local_for_intimate``, so an
intimate fragment is routed to the local provider even when the classification
stage is cloud-configured. The HTTP-level test drives that exact worker path.

**The deadline is not fully closed by those exclusions, and saying otherwise
would be the lie worth avoiding.** ``eddies`` and ``threads`` are served, and
both reach ``creek.link.link_engine._load_or_compute_embeddings``: on a cold
parquet cache they load the local sentence-transformer and embed every fragment
the cache does not already cover, which is minutes of work on a large vault.
Two things keep that honest rather than broken. It is a **local** model — the
egress guarantee is untouched, and this route can no more reach a network
provider than the classification half can. And the parquet is a cache, so the
work a long call performs is not lost: it lands, and a retry is the fast path.
From contract 0.55 (#2192) ``eddies`` and ``threads`` take the job path too,
paced like ``embeddings``; they remain synchronous only for a caller declaring
an earlier minor, for compatibility. When the local model cannot load at
all — the shipped image installs no ``embeddings`` extra, or the cache is empty
and the download is blocked — ``link_tool`` catches
:class:`~creek.link.embeddings.EmbeddingModelUnavailableError` and returns the
fixed :data:`~creek.link.embeddings.EMBEDDING_MODEL_UNAVAILABLE_REASON` refusal
(#2065), which this adapter maps to the static ``503 inference_unavailable``
(#2152; ``503 unavailable`` for a caller below contract 0.41); the model
name, cache path and underlying error stay in the tool's operator log (#2060).
A durable job that meets it, or an ``llm`` pass with no reachable provider,
ends ``failed`` with ``failure_code: "inference_unavailable"``.
A timed-out vault content lock is the tools' busy refusal and answers ``503
temporarily_unavailable``, as ``/v1/journal-entries`` does for its own (#2066);
a durable job that meets it ends ``failed`` with ``failure_code: "busy"``, the
same resubmit advice in the job's vocabulary (#2075).

**Both passes are idempotent and resumable**, which is what makes the
synchronous link route honest despite that deadline. ``run_classify``
short-circuits on the ``classification_method`` stamp it already wrote (the
OPS-001 resume contract), and a linker stage rewrites the same artefacts, so an
abandoned call followed by a retry converges rather than duplicating.
``complete`` on the classification response is the client's signal for which of
the two it is looking at. It is false for both file-processing errors and LLM
calls that exhausted their retries, because either condition leaves work for
the resumable pass to retry. It is also false when ``classify_tool`` withheld a
fragment recorded above the declared ceiling from an off-device model (#1748);
that work is left for a pass at a higher ceiling, not for a repeat of this one.
"""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any, Final, Literal, TypeAlias, TypeVar
from uuid import UUID

from pydantic import BaseModel, ValidationError

from creek._fslock import DEFAULT_LOCK_TIMEOUT_SECONDS
from creek._pacing import MANAGED_VAULT_CPU_DUTY_CYCLE, CpuPacer
from creek.classify.classify_engine import LLM_PROVIDER_UNAVAILABLE_REASON
from creek.classify.llm.consent import is_managed_vault
from creek.classify.llm.providers import REQUEST_KEY_REJECTED_REASON
from creek.classify.llm.request_key import InvalidRequestKeyError
from creek.generate.voice_judge import VOICE_MODEL_UNAVAILABLE_REASON
from creek.link.embeddings import (
    EMBEDDING_MODEL_UNAVAILABLE_REASON,
    EmbeddingModelUnavailableError,
)
from creek.vault.mutations import CONTENT_MUTATION_BUSY_REASON
from creek_mcp.api.models import (
    CLASSIFICATION_SCOPE_SINCE_MINOR,
    INFERENCE_UNAVAILABLE_SINCE_MINOR,
    JOB_FAILURE_CODE_SINCE_MINOR,
    LINK_CLUSTER_JOBS_SINCE_MINOR,
    LINK_NAMES_SINCE_MINOR,
    LINK_REQUEST_KEY_SINCE_MINOR,
    OK_STATUS,
    PROVENANCE_SINCE_MINOR,
    SPLIT_ROUTE_SINCE_MINOR,
    VOICE_REQUEST_KEY_SINCE_MINOR,
    ClassificationMethod,
    ClassificationRequest,
    ClassificationResponse,
    ErrorCode,
    JobAcceptedResponse,
    JobFailureCode,
    JobState,
    JobStatusResponse,
    LinkMethod,
    LinkRequest,
    LinkResponse,
    VoiceProfilesResponse,
    WireTierCeiling,
)
from creek_mcp.config_refusal import is_config_unavailable
from creek_mcp.httpapi.context import context_of
from creek_mcp.httpapi.deadline import write_off_loop
from creek_mcp.httpapi.errors import HTTP_OK, error_response, json_response
from creek_mcp.httpapi.generation import (
    declared_minor_at_least,
    served_job_failure_code,
    withheld_provenance_dropped,
)
from creek_mcp.httpapi.jobs import (
    StoredJob,
    claim_job,
    create_job,
    finish_job,
    requeue_unfinished,
    status_for,
)
from creek_mcp.httpapi.journal import journal_fragment_ids
from creek_mcp.httpapi.upload import projected_upload
from creek_mcp.httpapi.upload_staging import resume_staged_uploads
from creek_mcp.httpapi.vault import configured_vault, request_key_of, resolve_vault
from creek_mcp.tier_ceiling import TierCeiling
from creek_mcp.tools.classify import CONFIG_UNAVAILABLE_PREFIX as CLASSIFY_CONFIG_PREFIX
from creek_mcp.tools.classify import classify_tool
from creek_mcp.tools.handshake import vault_available
from creek_mcp.tools.link import CONFIG_UNAVAILABLE_PREFIX as LINK_CONFIG_PREFIX
from creek_mcp.tools.link import link_tool
from creek_mcp.tools.voice_profiles import voice_profiles_tool

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable, Sequence
    from contextlib import AbstractAsyncContextManager
    from pathlib import Path

    from starlette.applications import Starlette
    from starlette.requests import Request
    from starlette.responses import Response

    from creek.classify.llm.request_key import RequestKey
    from creek_mcp.httpapi.context import RequestContext
    from creek_mcp.httpapi.job_runtime import JobRuntime

logger = logging.getLogger(__name__)

HTTP_ACCEPTED: Final[int] = 202
"""A long-running pipeline request was durably queued."""

_UNKNOWN_METHOD_PREFIX: Final[str] = "unknown method "
"""How both tools open their unserved-method refusal, verbatim.

Unreachable from this surface by construction — the wire enums cannot express a
method either tool would reject — and mapped anyway, for the reason
:mod:`creek_mcp.httpapi.journal` maps ``TIER_REQUIRED_REASON``: the day a
relaxed field or a new caller path does produce it, it is published as the
caller error it is rather than as a server fault.
"""

_CONFIG_UNAVAILABLE_PREFIXES: Final[tuple[str, ...]] = (
    CLASSIFY_CONFIG_PREFIX,
    LINK_CONFIG_PREFIX,
)
"""The two tools' prefixes for a vault config that cannot load (#2097).

Each is followed by the exception's bare type name and nothing else.
"""

_INFERENCE_UNAVAILABLE_REASONS: Final[tuple[str, ...]] = (
    EMBEDDING_MODEL_UNAVAILABLE_REASON,
    LLM_PROVIDER_UNAVAILABLE_REASON,
    VOICE_MODEL_UNAVAILABLE_REASON,
)
"""The tools' fixed refusals that mean no inference route can run (#2152).

Matched by exact equality only, and typed ``str`` members so a non-string
``reason`` compares unequal instead of raising. Neither carries a model name,
a path or vendor text; that detail is on the tools' own operator records.
"""

_V1JobKind: TypeAlias = Literal["classification", "link", "voice"]
"""The durable job kinds this module admits (#1605, #2153)."""

_INTIMATE_SKIPPED: Final[str] = "intimate_skipped"
"""The ``LinkResponse`` key published from contract 0.46 (#2154)."""

_NAMES_PENDING: Final[str] = "names_pending"
"""The ``LinkResponse`` key published from contract 0.47 (#2159)."""

_SPLIT_ROUTE: Final[str] = "split_route"
"""The ``ClassificationResponse`` key published from contract 0.61 (#1921)."""

_RESULT_FIELD_SINCE: Final[tuple[tuple[str, str], ...]] = (
    (_INTIMATE_SKIPPED, LINK_REQUEST_KEY_SINCE_MINOR),
    (_NAMES_PENDING, LINK_NAMES_SINCE_MINOR),
    (_SPLIT_ROUTE, SPLIT_ROUTE_SINCE_MINOR),
)
"""Each optional pass-result key and the first minor that publishes it."""

_Request = TypeVar("_Request", bound=BaseModel)
"""Which published request one of the two handlers below is parsing."""

_Response = TypeVar("_Response", bound=BaseModel)
"""Which published response one of the two builders below produces."""


OWN_JOB_WAIT_SECONDS: Final[float] = DEFAULT_LOCK_TIMEOUT_SECONDS
"""Longest a synchronous pass waits for its own consumer's active job (#2132).

The content lock's own bound: before #2132 the pass would have waited that
long for the lock the job held, so waiting for the job instead adds an order,
not a new delay class."""


def pipeline_refusal_code(reason: str) -> ErrorCode:
    """Return the wire code for one of the two tools' refusal reasons.

    Total over what they can return, and failing closed to ``internal_error``:
    a reason this adapter cannot classify is one it must not narrate. That
    fallthrough is load-bearing rather than defensive. ``classify_tool`` now
    answers an unreachable LLM provider with the fixed
    :data:`~creek.classify.classify_engine.LLM_PROVIDER_UNAVAILABLE_REASON`
    (#2073), not the engine's ``str(exc)``, and that constant is deliberately
    left unmapped here so it still fails closed. No synchronous pass reaches
    it, since an ``llm`` classification always runs as a durable job, whose
    :func:`_failure_code` publishes it as ``inference_unavailable`` (#2152).
    The fallthrough is what keeps
    any future reason — fixed or not — from being narrated before someone
    decides on purpose what it should publish.

    A timed-out vault content lock is the tools' fixed
    :data:`~creek.vault.mutations.CONTENT_MUTATION_BUSY_REASON` and maps to
    ``temporarily_unavailable`` (#2066): the other writer finishes and a retry
    succeeds, the same disposition ``PUT /v1/journal-entries`` gives its own
    busy refusal (:func:`creek_mcp.httpapi.journal.journal_refusal_code`). The
    match is exact equality on the imported constant, never a prefix or
    substring test, so provider text that merely quotes it still fails closed.

    The writer's relayed key refused by its vendor on an ``eddies`` or
    ``threads`` stage (#2154) is the fixed
    :data:`~creek.classify.llm.providers.REQUEST_KEY_REJECTED_REASON` and maps,
    by exact equality, to ``424 request_key_rejected``: replace the key. Only
    a caller declaring contract 0.46 or later has its key honoured on this
    route, and every such caller can name the code (0.28).

    ``link_tool``'s fixed
    :data:`~creek.link.embeddings.EMBEDDING_MODEL_UNAVAILABLE_REASON` maps, by
    the same exact equality, to ``inference_unavailable`` (#2152): no retry
    installs a missing extra, unblocks a download or brings a pool live, so
    the client must stop until an operator acts, and it can now say *why*. A
    caller below contract 0.41 is served ``unavailable`` instead, the code
    #2060 published for the same condition (:func:`_served_refusal_code`).

    A vault config that cannot load is ``classification unavailable:
    <TypeName>`` or ``linking unavailable: <TypeName>`` and maps to
    ``temporarily_unavailable`` (#2097), the code ``POST /v1/reflections``
    gives the same fault (#2091). It is the one non-constant reason mapped
    here, and the match stays closed: a creek-owned prefix **and** a tail that
    is a bare type name (:func:`~creek_mcp.config_refusal.is_config_unavailable`),
    never a bare prefix test, so text that merely starts with the prefix — a
    path, a sentence, a newline — still fails closed. Before #2097 neither
    route caught the failure at all, and every broken config was a ``500``.

    Args:
        reason: The ``reason`` field of a structured tool refusal.

    Returns:
        The published :class:`~creek_mcp.api.models.ErrorCode`.
    """
    if reason.startswith(_UNKNOWN_METHOD_PREFIX):
        return ErrorCode.INVALID_REQUEST
    if reason == CONTENT_MUTATION_BUSY_REASON:
        return ErrorCode.TEMPORARILY_UNAVAILABLE
    if reason == EMBEDDING_MODEL_UNAVAILABLE_REASON:
        return ErrorCode.INFERENCE_UNAVAILABLE
    if reason == REQUEST_KEY_REJECTED_REASON:
        return ErrorCode.REQUEST_KEY_REJECTED
    if is_config_unavailable(reason, _CONFIG_UNAVAILABLE_PREFIXES):
        return ErrorCode.TEMPORARILY_UNAVAILABLE
    return ErrorCode.INTERNAL_ERROR


def _served_refusal_code(
    code: ErrorCode, *, serve_inference_unavailable: bool
) -> ErrorCode:
    """Return *code*, downgraded when the caller's vocabulary cannot name it.

    ``inference_unavailable`` arrived at contract 0.41 (#2152). A caller
    declaring an earlier minor vendored a closed ``ErrorCode`` without it, so
    it is served ``unavailable``: the same status and the same disposition,
    and exactly what it received for an unloadable embedding model before.

    Args:
        code: The code the adapter decided on.
        serve_inference_unavailable: Whether the caller declared
            :data:`~creek_mcp.api.models.INFERENCE_UNAVAILABLE_SINCE_MINOR`
            or later.

    Returns:
        The code to actually serve.
    """
    if code is ErrorCode.INFERENCE_UNAVAILABLE and not serve_inference_unavailable:
        return ErrorCode.UNAVAILABLE
    return code


async def _parsed(request: Request, model: type[_Request]) -> _Request | None:
    """Return the validated request body, or ``None`` when it does not validate.

    Args:
        request: The request in flight.
        model: The published request model governing this route.

    Returns:
        The parsed model, or ``None``. The caller renders one
        ``invalid_request`` for both an undecodable body and a schema failure,
        so a caller cannot tell which half of its request the server got far
        enough to look at.
    """
    try:
        return model.model_validate(await request.json())
    except (ValidationError, ValueError, UnicodeDecodeError):
        return None


def _vault_for(request: Request) -> Path | None:
    """Resolve the vault this request runs against, or ``None``.

    Probed with the same side-effect-free marker check ``GET /v1/capabilities``
    uses, *before* either tool runs. Both tools append to the audit log, and an
    audit append creates its parent directories — so an unprobed call against a
    missing vault would scaffold one from the network.

    Args:
        request: The request in flight.

    Returns:
        The vault root, or ``None`` when there is no readable vault.
    """
    vault: Path | None = configured_vault(request)
    if vault is None or not vault_available(vault):
        return None
    return vault


def _scope_fragment_ids(
    request: Request,
    vault: Path,
    context: RequestContext,
    journal_external_ids: list[str] | None,
) -> list[str] | None:
    """Resolve a scoped pass's journal ids to fragment ids, or ``None`` for all.

    Blocking (it reads the journal ledger), so it is only ever called from code
    already running off the event loop. The unscoped pre-0.16 journal location
    is searched too only when one consumer is configured, the rule withdrawal
    applies, so equal id text from two consumers can never cross (#2182).

    Args:
        request: The request in flight, naming the configured consumers.
        vault: The resolved vault root.
        context: The request's context, naming the authenticated consumer.
        journal_external_ids: The body's scope, or ``None``.

    Returns:
        The scope's fragment ids, or ``None`` for a whole-vault pass.
    """
    if journal_external_ids is None:
        return None
    return journal_fragment_ids(
        vault,
        context.consumer,
        journal_external_ids,
        allow_legacy=len(request.app.state.consumer_ids) == 1,
    )


def _link(
    request: Request,
    parsed: LinkRequest,
    context: RequestContext,
    request_key: RequestKey | None = None,
) -> dict[str, Any] | None:
    """Resolve the vault and run one linker stage, both off the event loop.

    Args:
        request: The request in flight, which names the vault to resolve.
        parsed: The validated body.
        context: The request's context, supplying the admitted ceiling and the
            authenticated consumer.
        request_key: The writer's relayed key (0.46+, #2154), or ``None``.

    Returns:
        The tool's return dict, or ``None`` when there is no readable vault.
    """
    vault = _vault_for(request)
    if vault is None:
        return None
    return link_tool(
        vault_path=vault,
        method=parsed.method.value,
        privacy_tier_ceiling=context.ceiling,
        consumer=context.consumer,
        request_key=request_key,
    )


def _served_result_fields(request: Request) -> frozenset[str]:
    """Return the optional pass-result keys this caller's minor publishes.

    Args:
        request: The request, whose declared minor decides.

    Returns:
        The keys of :data:`_RESULT_FIELD_SINCE` served to it.
    """
    return frozenset(
        key
        for key, since in _RESULT_FIELD_SINCE
        if declared_minor_at_least(request, since)
    )


def _without_unserved_result_fields(
    body: dict[str, Any], *, served: frozenset[str]
) -> dict[str, Any]:
    """Return *body* without an optional result key its caller cannot read.

    A caller below contract 0.46 vendored a closed ``LinkResponse`` without
    ``intimate_skipped`` (#2154), one below 0.47 without ``names_pending``
    (#2159), and one below 0.61 a closed ``ClassificationResponse`` without
    ``split_route`` (#1921). Applied at the top level of a synchronous link
    answer and to the ``result`` nested in ``GET /v1/jobs/{job_id}``; a key
    that is absent or ``None`` (a record written before its minor) is dropped
    too.

    Args:
        body: A ``model_dump(mode="json")`` mapping, mutated in place.
        served: The keys this caller's declared minor publishes.

    Returns:
        *body*, for use as an expression.
    """
    for level in (body, body.get("result")):
        if not isinstance(level, dict):
            continue
        for key, _since in _RESULT_FIELD_SINCE:
            if key not in served or level.get(key) is None:
                level.pop(key, None)
    return body


def _rendered(
    result: dict[str, Any] | None,
    context: RequestContext,
    build: Callable[[dict[str, Any]], _Response],
    *,
    serve_inference_unavailable: bool = False,
    served_result_fields: frozenset[str] = frozenset(),
) -> Response:
    """Project one tool's return onto its published response.

    The synchronous ``POST /v1/links`` stages' tail: the unreadable-vault
    answer, the refusal projection and the closed-model construction. Since
    #2156 no classification is synchronous — ``llm`` is the only method and it
    is always a durable job — so this is no longer shared with that route.

    Args:
        result: The tool's return dict, or ``None`` for "no readable vault".
        context: The request's context.
        build: Builds the success model from the tool's dict. The only place a
            response body is assembled, and both models it can build forbid
            extra fields — which is what makes "no fragment can be in this
            body" a property of the types rather than of this function's care.
        serve_inference_unavailable: Whether the caller's declared minor can
            name ``inference_unavailable`` (0.41). Defaults to the downgrade,
            so a route that forgets it serves the older ``unavailable``
            rather than a code its caller cannot parse.
        served_result_fields: The optional result keys the caller's minor
            publishes. Defaults to withholding every one.

    Returns:
        The ``200``, or the published refusal.
    """
    if result is None:
        return error_response(ErrorCode.UNAVAILABLE, context)
    if result.get("status") != OK_STATUS:
        code = _served_refusal_code(
            pipeline_refusal_code(str(result.get("reason", ""))),
            serve_inference_unavailable=serve_inference_unavailable,
        )
        # The code and the request id only — never the reason, which is the
        # tool's text and, for an unclassified provider failure, arbitrary
        # third-party text. The tool logs its own detail on its own logger.
        logger.warning(
            "pipeline tool refused as %s request_id=%s",
            code.value,
            context.request_id,
            extra={"request_id": context.request_id},
        )
        return error_response(code, context)
    try:
        payload = build(result)
    except (ValidationError, ValueError, KeyError, TypeError):
        # A success in a shape this contract cannot express: a key the tool did
        # not set, or a `tier_ceiling` the wire enum cannot name. Nothing a
        # caller can act on, so it is a server fault.
        return error_response(ErrorCode.INTERNAL_ERROR, context)
    return json_response(
        _without_unserved_result_fields(
            payload.model_dump(mode="json"), served=served_result_fields
        ),
        HTTP_OK,
    )


def _classification_model(
    result: dict[str, Any], *, method: ClassificationMethod
) -> ClassificationResponse:
    """Build the classification response from the tool's dict.

    Every count is read with ``[]`` rather than ``.get(..., 0)``: a missing one
    is a bug in the tool, and defaulting it to zero would report a silent no-op
    as a completed pass — the exact failure this route exists to prevent. The
    ``KeyError`` is caught one level up and rendered as the server fault it is.

    ``complete`` collapses both incomplete outcomes to one actionable boolean:
    the engine's ``errors`` list and its ``llm_call_failed`` count. Error entries
    name the file they failed on, so the list is a path disclosure wearing a
    diagnostic hat; provider exhaustion likewise needs only the retry signal,
    not provider detail. The reasons stay in the server log, where the operator
    who can act on them already is.

    Args:
        result: The tool's success dict.
        method: The classifier that ran — ``llm``, the only published one
            since #2156.

    Returns:
        The published classification model.
    """
    return ClassificationResponse(
        status=OK_STATUS,
        tier_ceiling=WireTierCeiling(result["tier_ceiling"]),
        method=method,
        total=int(result["total"]),
        classified=int(result["classified"]),
        preserved_manual=int(result["preserved_manual"]),
        preserved_llm=int(result["preserved_llm"]),
        privacy_tiers_assigned=int(result["privacy_tiers_assigned"]),
        retiered=int(result["retiered"]),
        praxis_marked=int(result["praxis_marked"]),
        tags_extracted=int(result["tags_extracted"]),
        # ``.get`` for the third: a record written before #1748 lacks it.
        complete=not result["errors"]
        and int(result["llm_call_failed"]) == 0
        and not result.get("withheld_above_ceiling"),
        # ``.get`` rather than ``[]``, unlike every count above: a job record
        # written before contract 0.19 carries no such key, and reclaiming one
        # must not become a server fault.
        inference_source=result.get("inference_source"),
        # ``.get``: and one written before contract 0.61 has no ``split_route``.
        split_route=result.get(_SPLIT_ROUTE),
    )


def _link_model(result: dict[str, Any]) -> LinkResponse:
    """Build the link response from the tool's dict.

    Args:
        result: The tool's success dict.

    Returns:
        The published link model.
    """
    return LinkResponse(
        status=OK_STATUS,
        tier_ceiling=WireTierCeiling(result["tier_ceiling"]),
        method=LinkMethod(result["method"]),
        fragment_count=int(result["fragment_count"]),
        link_count=int(result["link_count"]),
        largest_cluster_fragments=int(result["largest_cluster_fragments"]),
        clusters_split=int(result["clusters_split"]),
        oversized_discarded=int(result["oversized_discarded"]),
        # ``.get``: a job record written before contract 0.46 has no such key.
        intimate_skipped=result.get(_INTIMATE_SKIPPED),
        # And one written before contract 0.47 has no ``names_pending``.
        names_pending=result.get(_NAMES_PENDING),
    )


def _create_pipeline_job(
    request: Request,
    kind: _V1JobKind,
    method: str,
    retier: bool,
    context: RequestContext,
    journal_external_ids: list[str] | None = None,
) -> tuple[Path, StoredJob] | None:
    """Resolve the vault and durably queue one long-running pipeline pass.

    A scoped classification's journal ids are resolved to fragment ids here,
    off the event loop, and persisted on the record (#2182).
    """
    vault = _vault_for(request)
    if vault is None:
        return None
    record = create_job(
        vault,
        consumer=context.consumer,
        kind=kind,
        method=method,
        retier=retier,
        ceiling=context.ceiling.value,
        worker_id=_runtime(request).worker_id,
        fragment_ids=_scope_fragment_ids(request, vault, context, journal_external_ids),
    )
    return vault, record


def _runtime(request: Request) -> JobRuntime:
    """Return the process's shared job runtime (#1966)."""
    runtime: JobRuntime = request.app.state.pipeline_jobs
    return runtime


def _claimed_job(vault: Path, record: StoredJob) -> StoredJob | None:
    """Claim one queued record, retaining operational detail in the log."""
    try:
        return claim_job(vault, record.job_id, record.worker_id)
    except Exception:
        logger.exception("pipeline job %s could not be claimed", record.job_id)
        return None


def _finish_pipeline_job(
    vault: Path,
    claimed: StoredJob,
    result: ClassificationResponse | LinkResponse | VoiceProfilesResponse | None,
    failure_reason: str | None = None,
    failure_code: JobFailureCode | None = None,
) -> None:
    """Persist one terminal result without letting a disk fault escape a worker."""
    try:
        finish_job(
            vault,
            claimed.job_id,
            claimed.worker_id,
            result,
            failure_reason,
            failure_code,
        )
    except Exception:
        logger.exception("pipeline job %s could not record its result", claimed.job_id)


_PipelineOutcome: TypeAlias = tuple[
    ClassificationResponse | LinkResponse | VoiceProfilesResponse | None,
    str | None,
    JobFailureCode | None,
]
"""A pass's public result; why it failed when that result is ``None``, for the
operator; and the closed code a caller is shown when that code changes what it
should do or say (#1877, narrowed by #2152)."""


def _job_pacer() -> CpuPacer | None:
    """Return the CPU pacer a detached pipeline job runs under, or ``None``.

    Every job kind takes it: classification (#2177), the embeddings link
    stage, whose embed batches and resonance scan are CPU-bound too (#2179),
    and the voice pass's two corpus walks and sample copies (#2226).

    A managed vault's shared core is guaranteed 6.25% of one CPU; a job that
    runs flat out drains its burst balance and starves every ``/v1`` request
    behind it (incident 2026-11-29). A self-hosted vault keeps the unpaced
    pass its operator sized the machine for.

    Returns:
        A fresh :class:`~creek._pacing.CpuPacer` on a managed vault.
    """
    if not is_managed_vault():
        return None
    return CpuPacer(MANAGED_VAULT_CPU_DUTY_CYCLE)


def _classification_outcome(
    vault: Path, claimed: StoredJob, request_key: RequestKey | None
) -> _PipelineOutcome:
    """Run one classification job and project its outcome.

    An ``llm`` pass with no available classifier fails, on a managed vault as
    on a self-hosted one, with ``failure_code: "inference_unavailable"``
    (#2152). Until #2156 a managed vault ran the keyword ``rules`` pass in its
    place and reported success; no rules verdict stands in for the model now
    (epic #2155). The refusal still runs the escalate-only tier pass.
    """
    raw = classify_tool(
        vault_path=vault,
        method=claimed.method,
        retier=claimed.retier,
        privacy_tier_ceiling=TierCeiling(claimed.ceiling),
        consumer=claimed.consumer,
        request_key=request_key,
        pacer=_job_pacer(),
        fragment_ids=None
        if claimed.fragment_ids is None
        else tuple(claimed.fragment_ids),
    )
    if raw.get("status") != OK_STATUS:
        return None, _refusal_reason(raw), _failure_code(raw)
    return (
        _classification_model(raw, method=ClassificationMethod(claimed.method)),
        None,
        None,
    )


def _link_outcome(
    vault: Path, claimed: StoredJob, request_key: RequestKey | None = None
) -> _PipelineOutcome:
    """Run one link job and project its outcome.

    *request_key* is the writer's relayed key (#2154), in memory only; a
    vendor's refusal of it ends the job ``request_key_rejected``.
    """
    raw = link_tool(
        vault_path=vault,
        method=claimed.method,
        privacy_tier_ceiling=TierCeiling(claimed.ceiling),
        consumer=claimed.consumer,
        pacer=_job_pacer(),
        request_key=request_key,
    )
    if raw.get("status") != OK_STATUS:
        return None, _refusal_reason(raw), _failure_code(raw)
    return _link_model(raw), None, None


def _voice_outcome(
    vault: Path, claimed: StoredJob, request_key: RequestKey | None = None
) -> _PipelineOutcome:
    """Run one voice-profiles job and project its outcome (#2153).

    *request_key* is the writer's relayed key (0.50+, #2161), in memory only;
    a model judges the pass on it first. A pass no model could judge fails
    ``inference_unavailable``, a refused key ``request_key_rejected``, and a
    timed-out content lock is the tool's busy refusal, published
    ``failure_code: "busy"`` (#2075). It runs under :func:`_job_pacer`, as
    the classification and link jobs do (#2226).
    """
    raw = voice_profiles_tool(
        vault_path=vault,
        privacy_tier_ceiling=TierCeiling(claimed.ceiling),
        consumer=claimed.consumer,
        request_key=request_key,
        pacer=_job_pacer(),
    )
    if raw.get("status") != OK_STATUS:
        return None, _refusal_reason(raw), _failure_code(raw)
    return (
        VoiceProfilesResponse(
            status=OK_STATUS,
            tier_ceiling=WireTierCeiling(raw["tier_ceiling"]),
            profiles=int(raw["profiles"]),
            samples_written=int(raw["samples_written"]),
            samples_removed=int(raw["samples_removed"]),
        ),
        None,
        None,
    )


_OUTCOMES: Final[
    dict[str, Callable[[Path, StoredJob, RequestKey | None], _PipelineOutcome]]
] = {
    "classification": _classification_outcome,
    "link": _link_outcome,
    "voice": _voice_outcome,
}
"""Which runner executes each durable job kind."""


def _failure_code(raw: dict[str, Any]) -> JobFailureCode | None:
    """Return the published code for a tool's non-ok result, or ``None``.

    A refusal earns one when the code changes what the caller should do or
    say (#1877, narrowed by #2152), and each is matched by **exact equality**
    on the tool's fixed reason constant, never on any text a vendor or the
    engine wrote — the rule :func:`pipeline_refusal_code` applies on the
    synchronous path, so provider text that merely quotes a fixed reason still
    fails closed to ``None``:

    * the writer's request key refused by its vendor is
      :attr:`JobFailureCode.REQUEST_KEY_REJECTED` — replace the key;
    * a timed-out vault content lock is :attr:`JobFailureCode.BUSY` (#2075) —
      the condition the synchronous routes answer ``503
      temporarily_unavailable`` (#2066), so resubmit;
    * no inference route — ``link_tool``'s unloadable embedding model with no
      live pool, or ``classify_tool``'s ``llm`` pass with no reachable
      provider — is :attr:`JobFailureCode.INFERENCE_UNAVAILABLE` (#2152). The
      caller cannot remedy it, and that is the point of publishing it:
      codeless, it read as an unknown transient fault and a client promised
      its user a retry that cannot work. It is final for the vault until its
      operator adds a model or a pool, so do not resubmit.

    A vault config that cannot load (#2097) is still deliberately codeless,
    and every refusal's detail stays in the server log.

    Args:
        raw: The tool's non-ok result.

    Returns:
        The published :class:`JobFailureCode`, or ``None``.
    """
    if raw.get("status") != "refused":
        return None
    reason = raw.get("reason")
    if reason == REQUEST_KEY_REJECTED_REASON:
        return JobFailureCode.REQUEST_KEY_REJECTED
    if reason == CONTENT_MUTATION_BUSY_REASON:
        return JobFailureCode.BUSY
    if reason in _INFERENCE_UNAVAILABLE_REASONS:
        return JobFailureCode.INFERENCE_UNAVAILABLE
    return None


def _refusal_reason(raw: dict[str, Any]) -> str:
    """Return the private ``failure_reason`` for a tool's non-ok result.

    A refusal's ``reason`` is fixed text that names no fragment, so it is kept
    verbatim; anything else is recorded only by its status.
    """
    reason = raw.get("reason")
    if raw.get("status") == "refused" and isinstance(reason, str):
        return f"refused: {reason}"
    return f"status: {raw.get('status')}"


def _execute_pipeline_job(
    vault: Path, record: StoredJob, request_key: RequestKey | None = None
) -> None:
    """Claim, execute and terminally record one queued pipeline job.

    *request_key* is the writer's request-scoped key (ADR-0015), or ``None``.
    It rides to the worker in memory, as an argument, and is never part of the
    persisted :class:`~creek_mcp.httpapi.jobs.StoredJob`: a job reclaimed after
    a restart has no key and runs, or refuses, exactly as a keyless one.

    A failed job records why on its private record (``failure_reason``) and in
    the log; the public ``/v1/jobs`` body stays ``failed`` with a null result,
    plus ``failure_code`` when the caller can remedy the failure (#1877).
    """
    claimed = _claimed_job(vault, record)
    if claimed is None:
        return
    code: JobFailureCode | None = None
    try:
        result, reason, code = _OUTCOMES[claimed.kind](vault, claimed, request_key)
    except Exception as exc:
        # The detached worker has no response boundary. Collapse every tool or
        # projection failure to the public terminal state and retain the
        # diagnostic only in the operator's log. The record keeps the type
        # name alone: an exception's message can carry fragment text, and on
        # a managed vault the log's traceback drops it too (#2211).
        logger.exception("pipeline job %s failed", claimed.job_id)
        result, reason = None, f"exception: {type(exc).__name__}"
    if reason is not None:
        logger.warning("pipeline job %s failed: %s", claimed.job_id, reason)
    _finish_pipeline_job(vault, claimed, result, reason, code)


async def _accepted_job(
    request: Request,
    *,
    kind: _V1JobKind,
    method: str,
    retier: bool,
    context: RequestContext,
    request_key: RequestKey | None = None,
    journal_external_ids: list[str] | None = None,
) -> Response:
    """Durably queue at most one active pass per consumer and return its handle.

    Admission is event-loop serialised and the tracking collections are mutated
    only on that loop (:class:`~creek_mcp.httpapi.job_runtime.JobRuntime`).
    The detached worker never touches them, so correctness does not rely on
    cross-thread ``set`` operations being atomic.  A consumer already running an
    expensive pass first waits, at most :data:`OWN_JOB_WAIT_SECONDS`, for that
    pass to finish (#2132); one still running after that receives the
    contract's static ``unavailable`` refusal and can retry after polling its
    accepted job. Without the wait, whether a back-to-back request met the
    refusal was decided by how fast the first worker happened to finish.
    """
    runtime = _runtime(request)
    # Outside the admission lock, so one consumer's wait never stalls another's
    # admission. A job that finishes within the bound frees its slot before the
    # busy check below; one that does not still meets the documented refusal.
    await _after_own_job(request, context)
    async with runtime.admission_lock:
        if runtime.busy(context.consumer):
            return error_response(ErrorCode.UNAVAILABLE, context)

        queued = await write_off_loop(
            _create_pipeline_job,
            request,
            kind,
            method,
            retier,
            context,
            journal_external_ids,
        )
        if queued is None:
            return error_response(ErrorCode.UNAVAILABLE, context)
        vault, record = queued
        task = asyncio.create_task(
            asyncio.to_thread(_execute_pipeline_job, vault, record, request_key)
        )
        runtime.track(context.consumer, record.job_id, task, vault_pass=True)
    payload = JobAcceptedResponse(
        status="accepted", job_id=UUID(record.job_id), state=JobState.QUEUED
    )
    return json_response(payload.model_dump(mode="json"), HTTP_ACCEPTED)


def _run_in_order(vault: Path, records: Sequence[StoredJob]) -> None:
    """Execute one consumer's re-queued jobs, one after another, keyless."""
    for record in records:
        _execute_pipeline_job(vault, record)


def _by_consumer(records: Sequence[StoredJob]) -> dict[str, list[StoredJob]]:
    """Group *records* by consumer, keeping each consumer's order."""
    grouped: dict[str, list[StoredJob]] = {}
    for record in records:
        grouped.setdefault(record.consumer, []).append(record)
    return grouped


async def _requeue_and_track(runtime: JobRuntime, configured: Path | None) -> None:
    """Re-queue a dead worker's ``/v1`` jobs and start one task per consumer.

    Runs under the admission lock, so no consumer is admitted a new pass
    until its resumed jobs hold its slot: one active pass per consumer. A
    staged upload's job is resumed by the upload drain instead (#2129), which
    also removes staged bytes no job will run.
    """
    async with runtime.admission_lock:
        vault = await asyncio.to_thread(resolve_vault, configured)
        if vault is None:
            return
        requeued = await asyncio.to_thread(requeue_unfinished, vault, runtime.worker_id)
        for consumer, records in _by_consumer(requeued).items():
            task = asyncio.create_task(asyncio.to_thread(_run_in_order, vault, records))
            runtime.track_in_order(
                consumer, [r.job_id for r in records], task, vault_pass=True
            )
        await resume_staged_uploads(runtime, vault, projected_upload)


async def resume_unfinished_jobs(runtime: JobRuntime, configured: Path | None) -> None:
    """Resume the ``/v1`` jobs a dead worker left unfinished (#2203).

    Called once as the app starts. Each consumer's re-queued jobs run in one
    detached task, in the order they were admitted, exactly as an admitted
    job runs: claimed, executed, terminally recorded. A resumed job carries no
    request-scoped key, which was never persisted (ADR-0015); it runs, or
    refuses, exactly as a keyless one, so a pass that needed the writer's key
    and has no other route ends ``failed`` with ``inference_unavailable``.

    *runtime*'s :attr:`~creek_mcp.httpapi.job_runtime.JobRuntime.resume_pending`
    is cleared when this returns, whatever happened: a scan that cannot run is
    logged, and the records it would have re-queued are then recovered as
    ``worker_lost`` by their next poll, as before #2203, rather than read
    ``queued`` forever.

    Args:
        runtime: This process's job runtime.
        configured: The explicitly configured vault, or ``None`` to resolve
            it from ``creek_config.yaml``.
    """
    try:
        await _requeue_and_track(runtime, configured)
    except Exception:
        # The start-up resume has no response boundary; a failure here must
        # not stop the app from serving. The traceback stays in the log.
        logger.exception("pipeline job resume at start failed")
    finally:
        runtime.resume_pending = False


def resuming_lifespan(
    runtime: JobRuntime,
    configured: Path | None,
    inner: Callable[[Starlette], AbstractAsyncContextManager[None]] | None,
) -> Callable[[Starlette], AbstractAsyncContextManager[None]]:
    """Return the ``/v1`` app's lifespan: start the job resume, then run *inner*.

    The resume (:func:`resume_unfinished_jobs`) is scheduled in the
    background, so a cold start is not held for a scan of the job directory.
    Until it has re-queued what it found,
    :attr:`~creek_mcp.httpapi.job_runtime.JobRuntime.resume_pending` is set
    and a status read reports such a job ``queued``, never ``failed`` (#2203).

    Args:
        runtime: The app's job runtime, shared with every surface it serves.
        configured: The explicitly configured vault, or ``None`` to resolve it
            from ``creek_config.yaml`` when the resume runs.
        inner: The MCP surface's lifespan, or ``None`` when it is not mounted.

    Returns:
        A Starlette lifespan factory.
    """

    @asynccontextmanager
    async def lifespan(app: Starlette) -> AsyncIterator[None]:
        """Schedule the resume, serve, and let the resume settle on the way out.

        Args:
            app: The application, handed on to *inner*.

        Yields:
            Control, for as long as the application serves.
        """
        runtime.resume_pending = True
        resume = asyncio.create_task(resume_unfinished_jobs(runtime, configured))
        runtime.resume_task = resume
        try:
            if inner is None:
                yield
            else:
                async with inner(app):
                    yield
        finally:
            # Only the scan is awaited, never the jobs it started: those run
            # on worker threads a stopping process does not wait for, and a
            # job cut off here is resumed by the next start.
            await resume

    return lifespan


def _job_status(
    request: Request,
    context: RequestContext,
    active_job_ids: frozenset[str],
    resume_pending: bool,
) -> JobStatusResponse | None:
    """Resolve and read one consumer-bound job status off the event loop."""
    vault = _vault_for(request)
    if vault is None:
        return None
    return status_for(
        vault,
        request.path_params["job_id"],
        consumer=context.consumer,
        worker_id=_runtime(request).worker_id,
        active_job_ids=active_job_ids,
        resume_pending=resume_pending,
    )


async def _after_own_job(request: Request, context: RequestContext) -> None:
    """Let *context*'s consumer's active pipeline job finish first (#2132).

    A synchronous pass otherwise races its own consumer's detached job for the
    vault content lock, so the order the two ran in — and whether the
    consumer's next long request met the documented one-active-job ``503
    unavailable`` — was decided by thread scheduling. Bounded by
    :data:`OWN_JOB_WAIT_SECONDS`: past it the pass proceeds and meets the
    content lock's own bound, as before.

    Args:
        request: The request in flight.
        context: Its context, naming the consumer.
    """
    await _runtime(request).settle_vault_pass(
        context.consumer, timeout=OWN_JOB_WAIT_SECONDS
    )


def _scope_is_served(request: Request, parsed: ClassificationRequest) -> bool:
    """Whether this caller's declared minor published the body's scope (#2182).

    An unscoped body is served at every minor. A scoped one only from
    :data:`~creek_mcp.api.models.CLASSIFICATION_SCOPE_SINCE_MINOR`: an earlier
    caller's vendored schema has no such key.
    """
    return parsed.journal_external_ids is None or declared_minor_at_least(
        request, CLASSIFICATION_SCOPE_SINCE_MINOR
    )


async def handle_classification(request: Request) -> Response:
    """Classify the vault, or the caller's own named journal entries, and report counts.

    There is no *fragment* selector on this route, and adding one would be a
    mistake rather than a feature: a caller-supplied fragment id list would be
    an enumeration primitive over a corpus this consumer cannot read. From
    contract 0.40 the body may instead name the caller's own journal entries
    (``journal_external_ids``, #2182), resolved only inside its own journal
    namespace; a caller declaring an earlier minor that sends the field is
    refused ``invalid_request``.

    Every accepted request is an ``llm`` pass and answers ``202`` with a job
    handle (#2156). ``rules`` is no longer a published method, and a body that
    names it — or names no method, which once defaulted to it — fails the
    request schema and is refused ``invalid_request`` at every minor: no
    keyword pass is ever run in its place.

    Args:
        request: The request in flight.

    Returns:
        The published response or refusal.
    """
    context = context_of(request.scope)
    parsed = await _parsed(request, ClassificationRequest)
    if parsed is None or not _scope_is_served(request, parsed):
        return error_response(ErrorCode.INVALID_REQUEST, context)
    try:
        request_key = request_key_of(request)
    except InvalidRequestKeyError:
        return error_response(ErrorCode.INVALID_REQUEST, context)
    return await _accepted_job(
        request,
        kind="classification",
        method=parsed.method.value,
        retier=parsed.retier,
        context=context,
        request_key=request_key,
        journal_external_ids=parsed.journal_external_ids,
    )


def _link_runs_as_job(request: Request, method: LinkMethod) -> bool:
    """Whether this link stage is admitted as a durable job for this caller.

    ``embeddings`` always is (#1605). ``eddies`` and ``threads`` are from
    :data:`~creek_mcp.api.models.LINK_CLUSTER_JOBS_SINCE_MINOR` (#2192), so
    no whole-vault stage runs flat out on a request thread; a caller
    declaring an earlier minor vendored a synchronous ``200`` for them and is
    still served one.

    Args:
        request: The request, whose declared minor decides.
        method: The validated stage.

    Returns:
        ``True`` when the stage answers ``202`` with a job handle.
    """
    return method is LinkMethod.EMBEDDINGS or declared_minor_at_least(
        request, LINK_CLUSTER_JOBS_SINCE_MINOR
    )


async def handle_link(request: Request) -> Response:
    """Run one linker stage over the whole vault and report its counts.

    ``embeddings`` is always a durable job; ``eddies`` and ``threads`` are too
    for a caller declaring contract 0.55 or later (#2192), so the stage runs
    detached under the managed-vault pacer. An earlier caller is served them
    synchronously, and the rest of this docstring describes that path.

    ``eddies`` and ``threads`` embed every uncached fragment with the local
    sentence-transformer. When that model cannot load — no ``embeddings``
    extra on the image, or an empty cache with the download blocked — the
    engine raises
    :class:`~creek.link.embeddings.EmbeddingModelUnavailableError` (whose
    :class:`~creek.link.embeddings.EmbeddingRefusedError` subclass a non-local
    route raises for a refused text is caught alike). ``link_tool`` now turns
    it into the fixed
    :data:`~creek.link.embeddings.EMBEDDING_MODEL_UNAVAILABLE_REASON` refusal
    (#2065), which :func:`pipeline_refusal_code` maps to the static ``503
    inference_unavailable`` (#2152), served as the ``503 unavailable`` of
    #2060 to a caller below contract 0.41. The ``except`` below is kept as
    defence in depth: should the error ever escape the tool again, it still
    answers the same ``503`` rather than reaching the error boundary as
    ``500 internal_error``.

    From contract 0.46 (#2154) the route honours the writer's relayed key
    (``X-Creek-Provider`` / ``X-Creek-Provider-Key``) on a managed vault: when
    no pool answers, the embedding stages embed OPEN and PERSONAL titles on
    the writer's OpenAI key, never an INTIMATE one, which is skipped and
    counted in ``intimate_skipped``. The key rides to the worker in memory,
    never onto the job record. A malformed pair is ``422 invalid_request``; a
    key its vendor refuses is ``424 request_key_rejected`` on a synchronous
    stage and ``failure_code: "request_key_rejected"`` on the job. A caller
    declaring an earlier minor has the headers ignored, as before.

    Args:
        request: The request in flight.

    Returns:
        The published response or refusal.
    """
    context = context_of(request.scope)
    parsed = await _parsed(request, LinkRequest)
    if parsed is None:
        return error_response(ErrorCode.INVALID_REQUEST, context)
    keyed = declared_minor_at_least(request, LINK_REQUEST_KEY_SINCE_MINOR)
    try:
        request_key = request_key_of(request) if keyed else None
    except InvalidRequestKeyError:
        return error_response(ErrorCode.INVALID_REQUEST, context)
    if _link_runs_as_job(request, parsed.method):
        return await _accepted_job(
            request,
            kind="link",
            method=parsed.method.value,
            retier=False,
            context=context,
            request_key=request_key,
        )
    await _after_own_job(request, context)
    serve_inference = declared_minor_at_least(
        request, INFERENCE_UNAVAILABLE_SINCE_MINOR
    )
    try:
        result = await write_off_loop(_link, request, parsed, context, request_key)
    except EmbeddingModelUnavailableError as exc:
        # Defence in depth: ``link_tool`` already refuses this with a fixed
        # reason (#2065), so it reaches here only if a future change lets it
        # escape the tool. Never ``temporarily_unavailable``: as with
        # drive.py's operator-action refusals, no retry installs a missing
        # extra or unblocks a download, so RETRY_POLICY must tell the client
        # to stop backing off. The engine's message names the model,
        # the cache path and the third-party error — it rides the traceback
        # into the operator log only, never the message format and never the
        # wire.
        logger.exception(
            "link stage %s refused as unavailable: %s request_id=%s",
            parsed.method.value,
            type(exc).__name__,
            context.request_id,
            extra={"request_id": context.request_id},
        )
        return error_response(
            _served_refusal_code(
                ErrorCode.INFERENCE_UNAVAILABLE,
                serve_inference_unavailable=serve_inference,
            ),
            context,
        )
    return _rendered(
        result,
        context,
        _link_model,
        serve_inference_unavailable=serve_inference,
        served_result_fields=_served_result_fields(request),
    )


async def handle_voice_profiles(request: Request) -> Response:
    """Queue one voice pass over the vault and return its job handle (#2153).

    The pass is the two halves ``creek report --type voice`` runs: profiles
    under ``07-Voice/`` and register samples under
    ``07-Voice/Register-Samples/``, pruning the copies whose fragment left the
    corpus. It takes no body; the caller's admitted ceiling is the corpus
    ceiling. It shares the one-active-job-per-consumer admission and the vault
    content-mutation lock with classification and linking, so it answers
    ``503 unavailable`` while the same consumer's pass is still running, and
    its job fails ``busy`` when another writer holds the vault past the bound.

    From contract 0.50 (#2161) a model judges the pass, and the route honours
    the writer's relayed key (``X-Creek-Provider`` /
    ``X-Creek-Provider-Key``) for it: the key rides to the worker in memory,
    never onto the job record. A malformed pair is ``422 invalid_request``. A
    caller declaring an earlier minor has the headers ignored.

    Args:
        request: The request in flight.

    Returns:
        ``202`` with the job handle, or the published refusal.
    """
    context = context_of(request.scope)
    keyed = declared_minor_at_least(request, VOICE_REQUEST_KEY_SINCE_MINOR)
    try:
        request_key = request_key_of(request) if keyed else None
    except InvalidRequestKeyError:
        return error_response(ErrorCode.INVALID_REQUEST, context)
    return await _accepted_job(
        request,
        kind="voice",
        method="voice",
        retier=False,
        context=context,
        request_key=request_key,
    )


async def handle_job_status(request: Request) -> Response:
    """Return the current counts-only state of one consumer-bound job."""
    context = context_of(request.scope)
    # Snapshot on the event loop; the blocking job-file read receives an
    # immutable value instead of sharing the loop-owned set with a worker.
    runtime = _runtime(request)
    active_job_ids = frozenset(runtime.active_job_ids)
    status = await write_off_loop(
        _job_status, request, context, active_job_ids, runtime.resume_pending
    )
    if status is None:
        return error_response(ErrorCode.UNAVAILABLE, context)
    served_code = served_job_failure_code(request, status.failure_code)
    body = status.model_copy(update={"failure_code": served_code}).model_dump(
        mode="json"
    )
    if not declared_minor_at_least(request, JOB_FAILURE_CODE_SINCE_MINOR):
        # A caller below 0.26 vendored a closed body without the key (#1877).
        body.pop("failure_code")
    _without_unserved_result_fields(body, served=_served_result_fields(request))
    return json_response(
        withheld_provenance_dropped(
            body, serve=declared_minor_at_least(request, PROVENANCE_SINCE_MINOR)
        ),
        HTTP_OK,
    )
