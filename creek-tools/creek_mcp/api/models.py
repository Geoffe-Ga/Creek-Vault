"""Pydantic wire models for the Adepthood ``/v1`` HTTP application API (#1072).

Every name in this module is part of a published cross-repo contract. Adepthood
reads the JSON Schemas generated from these classes (see
:mod:`creek_mcp.api.bundle`), so a rename here is a contract change, not a
refactor.

**Remote by construction.** ``/v1`` is only ever reached over the network, and
:func:`creek_mcp.policy.admitted_ceiling` — the transport-neutral owner of the
rule since #1073, applied on the MCP side by
:meth:`creek_mcp.server._BoundedFastMCP.call_tool` — already caps every remote
caller at :data:`creek_mcp.policy.REMOTE_ADMITTED_CEILINGS` — ``open`` and
``personal``. :class:`WireTierCeiling` therefore has exactly two members. That
is deliberate: ``intimate`` is made unreachable *in the type*, in every wire
position (request tier, response tier, routed tier), rather than by a runtime
check somebody can later forget to call. There is no admissible value a
producer or a consumer could put on the wire that names it.

**No third tier reader (#1079).** Nothing in this module opens a file or reads
a fragment's ``privacy_tier``. Admission stays where it already lives —
:mod:`creek_mcp.tier_ceiling` at the boundary, and
:mod:`creek.classify.privacy_filter` for body-level filtering. These models are
declarative; the only executable code is a handful of validators.

**Framework-free.** No ``fastapi`` / ``starlette`` / ``uvicorn`` / ``httpx``
import may appear here (a test AST-checks it): #1074 chooses the framework, and
the vocabulary must not presuppose it.

**The error envelope echoes nothing.** :class:`ErrorEnvelope` carries exactly
``code``, ``message`` and ``request_id``, forbids extras, and draws its message
from :data:`ERROR_MESSAGES` — a table of constants that never sees caller data.
No message contains a ``{``, so no later refactor can turn one into a format
string that interpolates request material.

**``not_found`` is a routing code, never a content code.** It answers "there is
no such endpoint / no such capability on this server". It must never be emitted
for a vault object. Doing so would rebuild the existence oracle that #846,
#970, #972 and #1090 spent five issues collapsing: a caller who can tell "no
such fragment" from "you may not see this fragment" can enumerate the corpus
one id at a time without ever reading a byte of it. Every vault-object
non-answer — above the ceiling, purged, orphaned, schema-invalid, or deleted
out of band — collapses to :attr:`ErrorCode.PRIVACY_REFUSED` carrying
:data:`creek_mcp.read_gate.GENERIC_ABOVE_CEILING_REASON`.

That rule is enforced structurally as well as by this vocabulary. An AST sweep
over every module in :mod:`creek_mcp` pins the modules that may name
``NOT_FOUND`` at all to a routing-layer allowlist this one heads — see
``test_not_found_is_named_only_in_the_pinned_routing_modules`` in
``tests/test_v1_api_structure.py``, alongside
``test_not_found_is_constructed_once_in_the_routing_miss``, which pins the sole
``error_response(ErrorCode.NOT_FOUND, ...)`` site to the routing-miss handler.
"""

from __future__ import annotations

import re
from contextlib import suppress
from datetime import date
from enum import StrEnum
from ipaddress import ip_address
from types import MappingProxyType
from typing import TYPE_CHECKING, Annotated, Final, Literal, Self, TypeAlias
from urllib.parse import urlparse, urlsplit
from uuid import UUID

from pydantic import (
    AwareDatetime,
    BaseModel,
    Field,
    RootModel,
    field_validator,
    model_validator,
)

from creek_mcp.api.base import WireModel as _WireModel
from creek_mcp.api.completion_checks import (
    CompletionCandidate,
    CompletionCheckRequest,
    CompletionCheckResponse,
    CompletionHit,
)
from creek_mcp.api.inference import INFERENCE_SOURCE_PATTERN
from creek_mcp.api.reading_recommendations import (
    ReadingCandidate,
    ReadingRecommendation,
    ReadingRecommendationRequest,
    ReadingRecommendationResponse,
    ReadingSource,
)
from creek_mcp.contract import CONTRACT_VERSION
from creek_mcp.mcp_path import is_resource_path
from creek_mcp.read_gate import GENERIC_ABOVE_CEILING_REASON

if TYPE_CHECKING:
    from collections.abc import Mapping

# --------------------------------------------------------------------------
# Version vocabulary
# --------------------------------------------------------------------------

_MINOR_VERSION_COMPONENTS: Final[int] = 2
"""Leading dotted components that make up a contract *minor*."""

CONTRACT_MINOR: Final[str] = ".".join(
    CONTRACT_VERSION.split(".")[:_MINOR_VERSION_COMPONENTS]
)
"""The ``major.minor`` prefix of :data:`creek_mcp.contract.CONTRACT_VERSION`.

Derived rather than restated, so the published minor cannot drift from the
runtime version string it is a prefix of. Compatibility is negotiated at minor
granularity: a patch bump is invisible to the consumer, a minor bump is not.
"""

SUPPORTED_CONTRACT_MINORS: Final[tuple[str, ...]] = (
    CONTRACT_MINOR,
    "0.68",
    "0.67",
    "0.66",
    "0.65",
    "0.64",
    "0.63",
    "0.62",
    "0.61",
    "0.60",
    "0.59",
    "0.58",
    "0.57",
    "0.56",
    "0.55",
    "0.54",
    "0.53",
    "0.52",
    "0.51",
    "0.50",
    "0.49",
    "0.48",
    "0.47",
    "0.46",
    "0.45",
    "0.44",
    "0.43",
    "0.42",
    "0.41",
    "0.40",
    "0.39",
    "0.38",
    "0.37",
    "0.36",
    "0.35",
    "0.34",
    "0.33",
    "0.32",
    "0.31",
    "0.30",
    "0.29",
    "0.28",
    "0.27",
    "0.26",
    "0.25",
    "0.24",
    "0.23",
    "0.22",
    "0.21",
    "0.20",
    "0.19",
    "0.18",
    "0.17",
    "0.16",
    "0.15",
    "0.14",
    "0.13",
    "0.12",
    "0.11",
    "0.10",
    "0.9",
    "0.8",
    "0.7",
    "0.6",
    "0.5",
    "0.4",
    "0.3",
    "0.2",
)
"""Every contract minor this server can still serve.

The widening this constant's shape anticipated has happened three times.
Contract 0.3 (#1023) added the ``creek.upload`` tool; contract 0.4 (#1246)
gave ``creek.purge.*`` a third status, ``partial``, so an erasure that fell
short stops reporting unqualified ``ok``. Both moved the *MCP tool surface*
while no ``/v1`` wire shape moved at all.

Contract 0.5 (#1372) is the first that is not purely that. It gave
``creek.journal``, ``creek.upload`` and ``creek.link`` the operator advisories
they had been computing and dropping, and it added one **optional** field —
``warnings`` on :class:`JournalUpsertResponse` — to a published ``/v1``
response and its committed schema. Be precise about what that costs an older
client, because the honest answer is not "nothing": the field defaults to
``None`` and the route dumps with ``exclude_none``, so a write that produced
no advisory is byte-identical to what it was before, which is the ordinary
case — but a write that *did* produce one now carries an extra key regardless
of the minor the caller negotiated. A ``0.4`` consumer validating closed sees
it in exactly that case. It is retained here anyway, because refusing every
``0.4`` request outright is strictly worse than serving one that occasionally
carries a field the client can ignore, and the window is published on
``GET /v1/capabilities`` for a client that wants to move. ``0.4``, ``0.3`` and
``0.2`` are all retained and every client already sending
``X-Creek-Contract-Version: 0.2`` keeps being served.

Contract 0.6 (#1453) is a pure MCP-surface move again, of the 0.3/0.4 kind:
``creek.purge.*`` results gained ``ledger_rows_removed`` and
``meta_artifacts_removed``, two integer counters that reach the wire because
``_result_payload`` dumps every field of the result model. No ``/v1`` response
shape moved, so a ``0.5`` client is served byte-identically on every ``/v1``
route it already calls.

Contract 0.7 (#1494) is the same kind again, and the sharpest case yet for
widening rather than shifting. ``creek.journal`` and ``creek.upload`` stopped
defaulting ``tier`` to ``open`` and now refuse a call that omits it, so a
``0.6`` client's *MCP* writes genuinely have to change. Its ``/v1`` traffic
does not: ``JournalUpsertRequest.tier`` never had a default, so the HTTP
adapter already required what MCP now requires, and ``creek.upload`` has no
``/v1`` route to move. Dropping ``0.6`` here would therefore refuse a
correct-by-construction ``/v1`` client over a break it cannot even express.

Contract 0.8 (#1524) is the first since 0.2 that is **not** an MCP-only move:
it publishes a fifth ``/v1`` route, ``POST /v1/uploads``, and with it the
``upload`` capability, two wire models and one error code. Widening rather than
shifting costs a ``0.7`` client nothing at all, because every ``/v1`` shape it
already knows is byte-identical — the addition is a route it is not told about
and cannot reach. That last clause is enforced, not hoped for: see
:data:`CAPABILITY_SINCE_MINOR`, which drives both what
``GET /v1/capabilities`` advertises to a given caller and which callers
``POST /v1/uploads`` will answer.

Contract 0.9 (#873) is a 0.5-shaped move: two **optional** fields —
``related_praxis`` and ``related_eddies`` — on :class:`ReflectionResponse`, and
the two wire models they are made of. The route omits both keys when nothing
qualified, so a ``0.8`` client's ordinary reflection is byte-identical; and one
that finds an admitted compiled neighbour carries two extra keys — which a
``0.8`` consumer validating against its vendored, closed schema would reject
outright, not ignore. So the fields are gated on the declared minor via
:data:`RELATED_FIELDS_SINCE_MINOR`: a ``0.8`` caller is served the ``0.8``
shape, byte-for-byte, whether or not a neighbour qualified. ``0.8`` is retained
for the same reason ``0.4`` was retained at 0.5 — refusing it outright is
strictly worse — but retention alone was not enough here.

Contract 0.12 (#1292) is a pure MCP-surface move again, of the 0.3/0.4/0.6/0.7
kind and the plainest one in the list. ``creek.redact.scan``'s ``statistics``
object gains a fifth typed key, ``files_skipped_symlink``, the count of
symlinked children the scan declined because their target resolves outside the
scanned root — a counter that has been on ``ScanSummary`` and in
``report_markdown`` since #1087 and never reached the wire. No ``/v1`` route,
capability, wire model, error code or status moves and ``CONTRACT_MODELS`` is
unchanged, so a ``0.11`` client is answered byte-identically on every ``/v1``
route it calls and there is nothing for it to be refused over. ``0.11`` is
therefore retained here.

Contract 0.13 (#874) is a pure MCP-surface move of the same kind, and the
plainest instance of why this tuple **widens and never shifts**. It adds one
read-only MCP tool, ``creek.classify.entry``. No ``/v1`` route, capability,
wire model, error code, status or schema moves and ``CONTRACT_MODELS`` is
unchanged, so a ``0.12`` client is answered byte-identically on every ``/v1``
route it calls — it simply is not told about a tool it cannot reach over HTTP
anyway. The explicit ``"0.12"`` below is therefore the whole of what keeps this
change additive: without it, ``CONTRACT_MINOR`` moves to ``"0.13"`` and every
client still sending ``X-Creek-Contract-Version: 0.12`` is refused
``incompatible_version`` on every capability route, over a break it cannot
observe.

Contract 0.14 (#1605) widens the existing pipeline capability with two
asynchronous request members, a ``202`` response, two job wire models and
``GET /v1/jobs/{job_id}``. The short-method request and response bytes do not
move, and a ``0.13`` consumer cannot express either new method from its
vendored enums, so ``0.13`` remains served alongside every earlier minor.

Contract 0.15 (#1727) adds the ``voice-drafts`` capability, three resource
verbs, and five wire models. Every older response remains byte-identical;
``0.14`` is kept in the window and the since-minor gate both withholds and
refuses the new resource for clients whose vendored schema predates it.

Contract 0.18 (#1873) adds two optional request headers on the three
model-calling routes and one optional handshake field,
``request_key_providers``, withheld from callers below
:data:`REQUEST_KEYS_SINCE_MINOR`. Every ``0.17`` response is byte-identical,
so ``0.17`` stays in the window.

Contract 0.19 (#1894) adds ``inference_source`` to three published responses,
``inference_pool`` to the handshake, and the ``rate_limited`` code with its
``429``. All three are withheld from a caller below
:data:`PROVENANCE_SINCE_MINOR` — the two fields are omitted, and an admission
refusal is served to such a caller as ``temporarily_unavailable``, the code it
has always received for a shed request. So a ``0.18`` consumer validating its
vendored closed schemas is answered byte-identically and stays in the window.

Contract 0.20 (#1938) adds ``keyless_inference`` to the handshake, withheld
from callers below :data:`KEYLESS_INFERENCE_SINCE_MINOR`, so every response a
``0.19`` consumer can reach is byte-identical and ``0.19`` stays in the window.

Contract 0.21 (#1903 step 6) serves ``rate_limited`` on
``POST /v1/letters/{external_id}`` as well, so one per-account cap is reported
by one surface. No model, field or status is added — ``429`` was already in the
published set — and the only thing that moves is which route documents and
reaches it, withheld from callers below
:data:`LETTER_RATE_LIMITED_SINCE_MINOR`, which keeps every ``0.20`` letter
response exactly as that minor published it. It is 0.21 and not 0.20 precisely
because 0.20 had already shipped: see that constant for why reusing a published
minor would have been the break this window exists to prevent.

Contract 0.22 (#1968) adds the ``agent-activity`` capability, one read route
and three wire models. Every older response is byte-identical, and the
since-minor gate both withholds the capability from a ``0.21`` caller's
handshake and refuses it the route, so ``0.21`` stays in the window.

Contract 0.28 adds one error code, ``request_key_rejected``, and with it
``424`` joining the published status set. It is served only to callers
declaring :data:`REQUEST_KEY_REJECTED_SINCE_MINOR`; a ``0.27`` caller meeting
the same refused key is served the ``503 temporarily_unavailable`` it always
was, so every response it can reach is byte-identical and ``0.27`` stays in
the window.

Contract 0.29 (#2075) adds one member, ``busy``, to the closed
:class:`JobFailureCode` vocabulary ``GET /v1/jobs/{job_id}`` serves. It is
served only to callers declaring :data:`BUSY_FAILURE_CODE_SINCE_MINOR`; a
``0.28`` caller whose job met the same content-lock contention is served the
``failure_code: null`` it always was, so every response it can reach is
byte-identical and ``0.28`` stays in the window.

Contract 0.30 is MCP-only (``creek.revoice``'s voice gate) and moves no
``/v1`` shape.

Contract 0.31 (#2121) adds an advisory ``Retry-After`` header to
``temporarily_unavailable`` for callers declaring it, and 0.32 (#2122) moves
no ``/v1`` shape; each keeps its predecessor in the window.

Contract 0.33 (#2123) adds a second success on ``POST /v1/uploads``:
``202`` :class:`UploadManifestResponse`, for a Substack export's
``posts.csv`` uploaded loose. It is served only to callers declaring
:data:`UPLOAD_MANIFEST_SINCE_MINOR`; a ``0.32`` caller sending the same file
is served ``415 unsupported_source``, a refusal its vocabulary already holds,
and no fragment is written either way. Every other response it can reach is
byte-identical, so ``0.32`` stays in the window.

Each retired minor is spelled out rather than derived: :data:`CONTRACT_MINOR`
is a *prefix of* :data:`~creek_mcp.contract.CONTRACT_VERSION`, so bumping the
version alone silently drops the outgoing current minor out of this window and
strands every client still sending it.

It is a *list* on the wire because the compatibility window is expected to
widen before it ever narrows, and the client needs to see the whole window
without a second round trip. Drop an entry only when a ``/v1`` shape actually
stops being served.

Contract 0.23 (#1981) is MCP-only: ``creek.revoice`` and its process-local
``creek.jobs.read`` result add no HTTP route, capability or model. ``0.22``
therefore stays in this tuple alongside every earlier served minor.
"""

OK_STATUS: Final[Literal["ok"]] = "ok"
"""The sole success status on the journal-upsert and wheel envelopes.

Both carry ``status: "ok"`` and nothing else, because every non-success outcome
is an :class:`ErrorEnvelope` with its own HTTP status. A second success-ish
status value would give a consumer two places to look for failure.

Typed ``Literal["ok"]`` rather than ``str`` so a handler can *build* a response
from it: :attr:`JournalUpsertResponse.status` and :attr:`WheelResponse.status`
are themselves ``Literal["ok"]``, and a plain ``str`` constant would not satisfy
them under strict typing — leaving a handler to spell the literal a second time,
which is the drift this constant exists to prevent.
"""


# --------------------------------------------------------------------------
# Closed enums
# --------------------------------------------------------------------------


class WireTierCeiling(StrEnum):
    """The only two tier ceilings expressible on ``/v1``.

    ``/v1`` is remote by construction, and
    :func:`creek_mcp.policy.admitted_ceiling` refuses any remote call declaring
    a ceiling outside :data:`creek_mcp.policy.REMOTE_ADMITTED_CEILINGS` *before
    dispatch*. Since #1073 that decision is transport-neutral, so every adapter
    is meant to reach it the same way; the MCP surface does so today through
    :meth:`creek_mcp.server._BoundedFastMCP.call_tool`, and #1074 mounts the
    ``/v1`` handlers that will. This enum mirrors that frozenset, so
    ``intimate`` and ``all`` are not merely refused at runtime — they cannot be
    constructed at all, which is the half of the guarantee that does not depend
    on a handler remembering to ask.

    The same two values double as the wire's *tier* vocabulary (see
    :class:`JournalUpsertRequest`, :class:`JournalUpsertResponse` and
    :class:`ReflectionResponse`). The two vocabularies coincide by
    construction: the set of tiers a remote caller may name is exactly the set
    of ceilings a remote caller may declare, because a tier above the remote
    cap is one no remote request can reach in either direction.

    Attributes:
        OPEN: Openly publishable content only (ontology §13.2).
        PERSONAL: Adds personal — and, per #961, ``unclassified`` — content.
    """

    OPEN = "open"
    PERSONAL = "personal"


class Capability(StrEnum):
    """The capabilities ``/v1`` publishes.

    The list was identical for every minor in
    :data:`SUPPORTED_CONTRACT_MINORS` up to and including 0.7: contract 0.3
    grew the *MCP* tool surface (``creek.upload``, #1023) and added no ``/v1``
    route, so a ``0.2`` client and a ``0.7`` client were answered from the same
    four names. Contract 0.8 (#1524) ends that by publishing ``UPLOAD``, and
    the list is therefore **no longer minor-independent**: what a caller is
    told, and what it is served, are both keyed on
    :data:`CAPABILITY_SINCE_MINOR`.

    The values are also the directory names of the example matrix in
    :mod:`creek_mcp.api.bundle`, so the advertised capability list and the
    documented fixtures cannot name different things.

    Attributes:
        CAPABILITIES: Version and feature handshake; safe before any read.
        JOURNAL_UPSERT: Idempotent journal entry create/update.
        REFLECTIONS: Margin notes on an entry, care-guarded.
        WHEEL: Aggregate APTITUDE frequency distribution.
        UPLOAD: Idempotent document upload — base64 bytes plus a filename,
            dispatched to an ingestor by extension. Since contract 0.8.
        DRIVE_CONNECTOR: The read-only Google Drive connector's *state* and
            its two verbs — one incremental sync, and disconnection. Since
            contract 0.9 (#1527). Three routes rather than one, and one
            capability rather than three, because a client cannot usefully
            negotiate "may I read the connector's state" separately from "may
            I sync it": they are one feature, and splitting them would let a
            server advertise half a connector.

            **It does not include authorisation.** No route begins, completes
            or carries an OAuth flow; the credential is minted locally by
            ``creek gdrive --download`` and never leaves the host.
        PIPELINE: Whole-vault classification and linking — the two passes that
            turn ingested bytes into a *usable* corpus. Since contract 0.10
            (#1570). Two routes and one capability, for the
            ``drive-connector`` reason: a consumer cannot usefully negotiate
            "may I classify" apart from "may I link", because a classified
            corpus with no resonances is as inert as an unclassified one, and
            a server advertising half the pipeline would be advertising a
            vault it cannot finish.

            **It is the tightening half of the surface, not a widening one.**
            :data:`creek_mcp.tier_ceiling._TIER_RANK` admits ``unclassified``
            at ceiling ``personal``, so a network-seeded corpus is *already*
            readable by a remote consumer; classification is what can move a
            fragment up to ``intimate`` and out of that reach. Neither
            response carries a fragment id, a path or a byte of prose, which
            is what makes running the whole vault under a remote ceiling
            disclose nothing.
        VOICE_DRAFTS: AI-attributed draft upsert, recall, and retraction by a
            caller-owned external id. Since contract 0.15 (#1727).
        JOURNAL_WITHDRAW: Consumer-scoped, idempotent journal erasure. Since
            contract 0.16 (#1799).
        LETTERS: The vault writes one margin note's Voice Draft letter and
            stores it at a caller-owned external id. Since contract 0.17
            (#1862).
        AGENT_ACTIVITY: A content-free projection of the MCP audit chain —
            who asked the vault for what, when, and whether it was admitted.
            Since contract 0.22 (#1968).
        READING_RECOMMENDATIONS: A grounded reading suggestion. Since 0.25.
        EXPORT: The owner's own vault-held content — staged documents and
            every fragment, at every tier — paged by an opaque cursor. Since
            contract 0.27 (#2033). Served only to the vault's sole configured
            consumer, because uploads are not consumer-scoped on disk and
            nothing else can prove the caller owns them.
        VOICE_PROFILES: The owner's voice profiles and register samples,
            built from the corpus by a durable job whose result is counts
            only. Since contract 0.45 (#2153).
        PRAXIS: The ``04-Praxis`` pages the caller's ceiling admits, each
            with its sources and how it was derived: a listing and a read by
            page id. Since contract 0.49 (#2184).
        STAND_IN_RESET: The owner's reset of what the removed keyword and
            rules stand-ins wrote, dry run first, counts only. Since contract
            0.51 (#2163). Served only to the vault's sole configured consumer.
        ACCESS_LOG: The content-free, separately hash-chained record of every
            request that reached a tool, paged by ``seq`` with the chain head,
            so the owner's side can copy it off the vault and check it has not
            changed. Since contract 0.53 (#2210). Served only to the vault's
            sole configured consumer.
        UPLOAD_BUNDLE: One ZIP of loose documents, each under its own
            declared ``external_id`` and ingested exactly as a lone upload of
            it would be, answered one outcome per member. Since contract 0.58
            (#2309).
        COMPLETION_CHECKS: Which of the caller's tracked habits and practices
            one entry says were done, read by a model. Since contract 0.66
            (#2392).
    """

    CAPABILITIES = "capabilities"
    JOURNAL_UPSERT = "journal-upsert"
    REFLECTIONS = "reflections"
    WHEEL = "wheel"
    UPLOAD = "upload"
    DRIVE_CONNECTOR = "drive-connector"
    PIPELINE = "pipeline"
    VOICE_DRAFTS = "voice-drafts"
    JOURNAL_WITHDRAW = "journal-withdraw"
    LETTERS = "letters"
    AGENT_ACTIVITY = "agent-activity"
    READING_RECOMMENDATIONS = "reading-recommendations"
    EXPORT = "export"
    VOICE_PROFILES = "voice-profiles"
    PRAXIS = "praxis"
    STAND_IN_RESET = "stand-in-reset"
    ACCESS_LOG = "access-log"
    UPLOAD_BUNDLE = "upload-bundle"
    COMPLETION_CHECKS = "completion-checks"


_FOUNDING_MINOR: Final[str] = "0.2"
"""The minor ``/v1`` was first published at; the four founding capabilities."""

_UPLOAD_MINOR: Final[str] = "0.8"
"""The minor ``upload`` was published at (#1524).

A literal, deliberately, and **not** :data:`CONTRACT_MINOR`. Written as the
derived constant it would silently follow the next bump forward, at which point
every client pinned to 0.8 — the very clients this table exists to serve — would
stop being told about a capability they negotiated correctly for.
"""

_DRIVE_CONNECTOR_MINOR: Final[str] = "0.9"
"""The minor ``drive-connector`` was published at (#1527).

A literal for the same reason :data:`_UPLOAD_MINOR` is one: written as
:data:`CONTRACT_MINOR` it would follow the next bump forward and stop
advertising the capability to the very clients pinned to the minor that
introduced it.
"""

_PIPELINE_MINOR: Final[str] = "0.10"
"""The minor ``pipeline`` was published at (#1570).

A literal for the same reason :data:`_UPLOAD_MINOR` is one. It is also the
first double-digit minor this contract has had, which is why
:func:`minor_at_least` compares componentwise as integers: a string compare
would sort ``"0.10"`` below ``"0.8"`` and hide the capability from precisely
the clients new enough to negotiate it.
"""

_VOICE_DRAFTS_MINOR: Final[str] = "0.15"
"""The minor ``voice-drafts`` was published at (#1727).

A literal for the same reason :data:`_UPLOAD_MINOR` is one: using the derived
current minor would silently move the capability forward on the next bump and
hide it from clients that correctly vendored contract 0.15.
"""

_JOURNAL_WITHDRAW_MINOR: Final[str] = "0.16"
"""The minor ``journal-withdraw`` was published at (#1799).

Literal so a later contract bump cannot hide the capability from clients that
correctly vendored 0.16.
"""

_LETTERS_MINOR: Final[str] = "0.17"
"""The minor ``letters`` was published at (#1862).

Literal so a later contract bump cannot hide the capability from clients that
correctly vendored 0.17.
"""

_AGENT_ACTIVITY_MINOR: Final[str] = "0.22"
"""The minor ``agent-activity`` was published at (#1968).

Literal so a later contract bump cannot hide the capability from clients that
correctly vendored 0.22.
"""

_EXPORT_MINOR: Final[str] = "0.27"
"""The minor ``export`` was published at (#2033).

Literal so a later contract bump cannot hide the capability from clients that
correctly vendored 0.27.
"""

_VOICE_PROFILES_MINOR: Final[str] = "0.45"
"""The minor ``voice-profiles`` was published at (#2153).

Literal so a later contract bump cannot hide the capability from clients that
correctly vendored 0.45.
"""

_PRAXIS_MINOR: Final[str] = "0.49"
"""The minor ``praxis`` was published at (#2184).

Literal so a later contract bump cannot hide the capability from clients that
correctly vendored 0.49.
"""

_STAND_IN_RESET_MINOR: Final[str] = "0.51"
"""The minor ``stand-in-reset`` was published at (#2163).

Literal so a later contract bump cannot hide the capability from clients that
correctly vendored 0.51.
"""

UPLOAD_BUNDLE_SINCE_MINOR: Final[str] = "0.58"
"""The minor ``upload-bundle`` and ``POST /v1/upload-bundles`` arrive at (#2309).

A caller declaring an earlier minor is neither told about nor served the
route. A literal for the reason :data:`_UPLOAD_MINOR` is.
"""

UPLOAD_IF_EXISTS_SINCE_MINOR: Final[str] = "0.57"
"""First minor whose ``POST /v1/uploads`` takes an ``if_exists`` (#2308).

From it, :class:`UploadRequest` accepts an optional ``if_exists`` of
``replace`` (the default) or ``refuse``, and a ``refuse`` that would replace a
different document is answered ``409 document_exists``. A caller declaring an
earlier minor that sends ``if_exists`` — either value — is refused
``invalid_request``, because its vendored schema has no such key, and is never
served the code. A request with no ``if_exists`` is served exactly as before
at every minor. It is a literal for the reason :data:`_UPLOAD_MINOR` is.
"""

ACCESS_LOG_SINCE_MINOR: Final[str] = "0.53"
"""The minor ``access-log`` and the ``X-Creek-On-Behalf-Of`` header arrive at (#2210).

From it every route that declares a contract minor reads the optional header,
refuses a malformed one ``invalid_request``, and records a well-formed one on
the request's access rows; a caller declaring an earlier minor has the header
ignored. A literal for the reason :data:`_UPLOAD_MINOR` is.
"""

JOURNAL_REVISION_SINCE_MINOR: Final[str] = "0.52"
"""First minor whose journal writes and withdrawals take a ``revision`` (#2233).

From it, ``PUT /v1/journal-entries/{external_id}`` accepts an optional
``revision`` in its body and ``DELETE`` the same as a ``revision`` query
parameter; a revisioned write at or below the entry's tombstone or last applied
revision is refused ``409 stale_revision``; and the handshake carries
``journal_revisions``. A caller declaring an earlier minor that sends a
revision is refused ``invalid_request``, because its vendored schema has no
such key, and is never served the code or the flag. It is a literal for the
reason :data:`_UPLOAD_MINOR` is.
"""

MAX_JOURNAL_REVISION: Final[int] = 2**53 - 1
"""The largest journal ``revision`` accepted: the largest exact JSON integer.

A bound so every consumer language reads the same number back, including a
JavaScript one, whose numbers lose integer precision above it.
"""

JOURNAL_REVISION_PATTERN: Final[str] = r"^[1-9][0-9]{0,15}$"
"""The canonical decimal a ``DELETE`` ``revision`` query parameter must spell.

No sign, no padding, no leading zero and no whitespace, so one revision has
one spelling; the numeric bound is :data:`MAX_JOURNAL_REVISION`.
"""

PRAXIS_MAX_LISTED: Final[int] = 100
"""Most pages one ``GET /v1/praxis`` (and ``creek.praxis.read``) listing holds.

A vault's praxis set is small, so the listing has no pagination (#2184).
"""

LINK_REQUEST_KEY_SINCE_MINOR: Final[str] = "0.46"
"""First minor whose ``POST /v1/links`` honours a writer's relayed key (#2154).

From it, the ``embeddings``, ``eddies`` and ``threads`` stages may embed on the
writer's own OpenAI key when no pool answers; ``LinkResponse`` carries
``intimate_skipped``; and the handshake carries
``embedding_request_key_providers``. A caller declaring an earlier minor has
the key headers ignored on this route, exactly as before, and is served
byte-identical bodies without either field. It is a literal for the reason
:data:`_UPLOAD_MINOR` is.
"""

VOICE_REQUEST_KEY_SINCE_MINOR: Final[str] = "0.50"
"""First minor whose ``POST /v1/voice-profiles`` honours a writer's relayed key (#2161).

From it the voice pass is judged by a model: which passages a register keeps,
and its metaphor families and rhetorical moves. The writer's relayed key leads,
then the vault's own ``classification`` routes. A job no model could judge
still writes its measurements and fails ``inference_unavailable``. A caller
declaring an earlier minor has the key headers ignored on this route, exactly
as before. It is a literal for the reason :data:`_UPLOAD_MINOR` is.
"""

LINK_CLUSTER_JOBS_SINCE_MINOR: Final[str] = "0.55"
"""First minor whose ``eddies`` and ``threads`` link stages are durable jobs (#2192).

From it ``POST /v1/links`` answers every stage ``202`` with a job handle, and
the stage runs detached under the managed-vault CPU pacer, as ``embeddings``
has since #1605; ``GET /v1/jobs/{job_id}`` serves the same ``LinkResponse``
the synchronous route returned. A caller declaring an earlier minor is served
``eddies`` and ``threads`` synchronously with ``200``, exactly as before. It
is a literal for the reason :data:`_UPLOAD_MINOR` is.
"""

LINK_NAMES_SINCE_MINOR: Final[str] = "0.47"
"""First minor whose ``LinkResponse`` carries ``names_pending`` (#2159).

From it, eddy and thread pages are named by a model and a page no model could
name is counted. A caller declaring an earlier minor is served the body
without the key. It is a literal for the reason :data:`_UPLOAD_MINOR` is.
"""

REQUEST_KEYS_SINCE_MINOR: Final[str] = "0.18"
"""First contract minor whose handshake carries ``request_key_providers`` (#1873).

The field-level gate :data:`RELATED_FIELDS_SINCE_MINOR` set the pattern for:
every published response schema is closed, so a ``0.17`` consumer validating
against its vendored :class:`CapabilitiesResponse` would reject the whole
handshake on the new key. It is a literal for the reason
:data:`_UPLOAD_MINOR` is.
"""

RELATED_FIELDS_SINCE_MINOR: Final[str] = "0.9"
"""First contract minor whose ``ReflectionResponse`` carries the #873 fields.

The same two-sided rule :data:`CAPABILITY_SINCE_MINOR` enforces for routes,
applied to *fields*: a client is served only what the minor it declared can
describe.

It is load-bearing rather than decorative because every published response
schema sets ``additionalProperties: false``. A ``0.8`` consumer that vendored
the ``0.8`` ``ReflectionResponse`` and validates closed does **not** "ignore" an
unknown key — it rejects the entire response. Emitting ``related_praxis`` to a
caller that declared ``0.8`` would therefore break exactly the consumer #873
exists to unblock, and only on the reflections that found a compiled neighbour,
which is the worst possible distribution of a failure.
"""

PROVENANCE_SINCE_MINOR: Final[str] = "0.19"
"""First contract minor that may see ADR-0016's three additions (#1894).

One constant for all three — ``inference_source`` on the three model-backed
responses, ``inference_pool`` on the handshake, and the ``rate_limited`` code —
because they are one contract change and a consumer that can name any of them
can name all of them. Splitting it into three would let a future edit withhold
the field while serving the code, which is a combination no vendored schema
describes. It is a literal for the reason :data:`_UPLOAD_MINOR` is.
"""

SPLIT_ROUTE_SINCE_MINOR: Final[str] = "0.61"
"""First minor whose ``ClassificationResponse`` carries ``split_route`` (#1921).

A caller declaring an earlier minor vendored a closed body without the key, so
it is withheld from that caller. It is a literal for the reason
:data:`_UPLOAD_MINOR` is.
"""

VOICE_DRAFT_ABSENT_DELETE_SINCE_MINOR: Final[str] = "0.62"
"""First minor that is told ``deleted`` for a Voice Draft that is absent (#1854).

``DELETE /v1/voice-drafts/{external_id}`` of an empty slot confirms the absence
to a caller declaring this minor or later, so a retry after a lost
acknowledgement converges. An earlier caller is still answered
``privacy_refused``, as its contract published. It is a literal for the reason
:data:`_UPLOAD_MINOR` is.
"""

_COMPLETION_CHECKS_MINOR: Final[str] = "0.66"
"""First minor that publishes ``POST /v1/completion-checks`` (#2392)."""

PAST_NOTES_SINCE_MINOR: Final[str] = "0.63"
"""First minor whose reflections name the past notes they draw on (#2288).

``ReflectionRequest`` takes ``journal_external_id``, ``ReflectionNote`` may
carry ``past_note`` and ``ReflectionResponse`` may carry
``past_notes_unavailable``. A caller declaring an earlier minor that sends the
request field is refused ``invalid_request``, and is sent neither response
field. It is a literal for the reason :data:`_UPLOAD_MINOR` is.
"""

LETTER_BESIDE_SINCE_MINOR: Final[str] = "0.67"
"""First minor whose letters are read beside a course and past notes (#2531).

``LetterRequest`` takes ``course``, ``journal_external_id`` and ``care``, and
``LetterResponse`` may carry ``past_notes``. A caller declaring an earlier minor
that sends one of the request fields is refused ``invalid_request``, and its
letters are read beside no past note, since it could not be told of one. It is a
literal for the reason :data:`_UPLOAD_MINOR` is.
"""

KEYLESS_INFERENCE_SINCE_MINOR: Final[str] = "0.20"
"""First contract minor whose handshake carries ``keyless_inference`` (#1938).

Its own constant rather than :data:`PROVENANCE_SINCE_MINOR`, because it is its
own contract change: a ``0.19`` consumer vendored a closed
:class:`CapabilitiesResponse` without it. It is a literal for the reason
:data:`_UPLOAD_MINOR` is.
"""

AGENT_MCP_SINCE_MINOR: Final[str] = "0.24"
"""First minor with allocation-specific ``agent_mcp`` handshake metadata.

Older declared minors omit the field entirely. Unversioned discovery exposes
the current contract, so an application can learn this optional connection
without changing the minor it already speaks on the content routes.
"""

REQUEST_KEY_REJECTED_SINCE_MINOR: Final[str] = "0.28"
"""First minor that may meet ``request_key_rejected`` on a synchronous route.

``POST /v1/reflections`` and ``POST /v1/letters/{external_id}`` serve the code
when the vendor refuses the writer's request-scoped key (ADR-0015). A caller
declaring an earlier minor vendored a closed :class:`ErrorCode` without it, and
the document that minor published records no ``424`` on either route, so it is
served ``temporarily_unavailable`` — exactly what it received for the same
refused key before — by
:func:`creek_mcp.httpapi.generation.served_error_code`. One constant for both
routes, because both began serving the code in the same change. It is a
literal for the reason :data:`_UPLOAD_MINOR` is.
"""

RETRY_AFTER_ON_TEMPORARILY_UNAVAILABLE_SINCE_MINOR: Final[str] = "0.31"
"""First minor whose ``temporarily_unavailable`` carries ``Retry-After`` (#2121).

Every ``503 temporarily_unavailable`` served to a caller declaring this minor or
later carries the advisory
:data:`~creek_mcp.httpapi.errors.TRANSIENT_RETRY_AFTER_SECONDS` wait, whichever
layer refused: a route meeting the vault content-mutation lock held by a
classify or link pass, the concurrency shedder, or the request deadline. A
caller declaring an earlier minor is served the response its minor published,
byte-identical, without the header. It is a literal for the reason
:data:`_UPLOAD_MINOR` is.
"""

RELATED_SURFACES_SINCE_MINOR: Final[str] = "0.36"
"""First minor whose reflections and letters carry the #2127 related fields.

``ReflectionResponse`` gains ``related_threads``; ``LetterResponse`` gains
``related_praxis``, ``related_eddies`` and ``related_threads``. One constant
for all four because they are one contract change: a consumer that vendored
the ``0.36`` schemas can describe every one of them, and an earlier one
validates closed schemas carrying none, so each key is omitted for it. It is a
literal for the reason :data:`_UPLOAD_MINOR` is.
"""

VOICE_SINCE_MINOR: Final[str] = "0.35"
"""First minor whose letters and reflections carry ``voice`` (#2126).

``LetterResponse`` and ``ReflectionResponse`` say whether the owner's own style
was applied (``owner``) or the generic Higher Self voice was
(``higher_self``). A caller declaring an earlier minor vendored closed response
schemas without the key, so it is omitted for them and their bodies are
byte-identical. It is a literal for the reason :data:`_UPLOAD_MINOR` is.
"""

JOB_FAILURE_CODE_SINCE_MINOR: Final[str] = "0.26"
"""First minor whose ``GET /v1/jobs/{job_id}`` body carries ``failure_code`` (#1877).

Older declared minors vendored a closed :class:`JobStatusResponse` without it,
so the key is omitted for them and their failed body is byte-identical. It is
a literal for the reason :data:`_UPLOAD_MINOR` is.
"""

BUSY_FAILURE_CODE_SINCE_MINOR: Final[str] = "0.29"
"""First minor that may be served ``failure_code: "busy"`` on a job (#2075).

A caller declaring 0.26 through 0.28 vendored a closed :class:`JobFailureCode`
holding only ``request_key_rejected``, so a job that ended busy is served to it
as ``failure_code: null`` — exactly what it received for the same failure
before — and below 0.26 the key is omitted altogether
(:data:`JOB_FAILURE_CODE_SINCE_MINOR`). The stored record keeps ``busy``
whichever minor reads it: the downgrade is a property of the response. It is a
literal for the reason :data:`_UPLOAD_MINOR` is.
"""

INFERENCE_UNAVAILABLE_SINCE_MINOR: Final[str] = "0.41"
"""First minor that may be served ``inference_unavailable`` (#2152).

One constant for both vocabularies the code joined in the same change:
:attr:`JobFailureCode.INFERENCE_UNAVAILABLE` on ``GET /v1/jobs/{job_id}`` and
:attr:`ErrorCode.INFERENCE_UNAVAILABLE` on the synchronous ``POST /v1/links``
stages. A caller declaring an earlier minor vendored both closed vocabularies
without it, so it is served what it always received for the same condition:
``failure_code: null`` on the job, ``503 unavailable`` on the link route. It
is a literal for the reason :data:`_UPLOAD_MINOR` is.
"""

INTERRUPTED_FAILURE_CODE_SINCE_MINOR: Final[str] = "0.56"
"""First minor that may be served ``failure_code: "interrupted"`` on a job (#2203).

A caller declaring an earlier minor vendored a closed :class:`JobFailureCode`
without it, so a job given up after too many restarts is served to it as
``failure_code: null``. It is a literal for the reason :data:`_UPLOAD_MINOR`
is.
"""

UPLOAD_STAGING_SINCE_MINOR: Final[str] = "0.59"
"""First minor whose busy ``POST /v1/uploads`` is staged rather than refused (#2129).

From it, an upload that meets the vault content-mutation lock held — a
classify or link pass, another writer — is answered ``202``
:class:`UploadStagedResponse` with a job handle, and is ingested when the lock
frees; its outcome is read on ``GET /v1/jobs/{job_id}``, whose ``result`` may
then be an :class:`UploadResponse` or :class:`UploadManifestResponse`, and
whose ``failure_code`` may carry the four upload refusals of
:class:`JobFailureCode`. A caller declaring an earlier minor vendored neither
the body nor those codes, so it is answered the ``503
temporarily_unavailable`` it always was. It is a literal for the reason
:data:`_UPLOAD_MINOR` is.
"""

UPLOAD_MANIFEST_SINCE_MINOR: Final[str] = "0.33"
"""First minor that may be served ``202`` :class:`UploadManifestResponse` (#2123).

A caller declaring an earlier minor vendored ``POST /v1/uploads`` with one
success, ``200`` :class:`UploadResponse`, which needs a ``fragment_id`` a
manifest does not have. It is served ``415 unsupported_source`` for the same
upload instead. It is a literal for the reason :data:`_UPLOAD_MINOR` is.
"""

AGENT_MCP_URL_MAX_CHARS: Final[int] = 2048
"""Inclusive bound on the two public, non-secret OAuth endpoint identifiers."""

_AGENT_MCP_URL_PATTERN: Final[str] = r"^https://[\x21\x23-\x5b\x5d-\x7e]+$"
"""HTTPS with printable ASCII only, excluding quotes and backslashes."""

_AGENT_MCP_LOCAL_SUFFIXES: Final[tuple[str, ...]] = (
    ".localhost",
    ".localdomain",
    ".local",
    ".internal",
    ".lan",
    ".home",
    ".home.arpa",
)


def _public_agent_host(host: str) -> bool:
    """Reject local address forms without resolving or dereferencing a hostname.

    Args:
        host: The parsed hostname from a configured endpoint.

    Returns:
        Whether the hostname is public-shaped: a global literal IP or a dotted
        DNS name outside reserved local forms. This is not a reachability probe.
    """
    canonical = host.rstrip(".").lower()
    if "%" in canonical:
        return False
    with suppress(ValueError):
        return ip_address(canonical).is_global
    numeric = all(
        part.isdecimal() or part.startswith("0x") for part in canonical.split(".")
    )
    return (
        "." in canonical
        and canonical != "localhost"
        and not canonical.endswith(_AGENT_MCP_LOCAL_SUFFIXES)
        and not numeric
    )


LETTER_RATE_LIMITED_SINCE_MINOR: Final[str] = "0.21"
"""First contract minor that may meet ``rate_limited`` on the letter route.

A *second* since-minor for one code, and the distinction it carries is which
question is being asked. ``rate_limited`` and its ``429`` are 0.19's, so
:data:`PROVENANCE_SINCE_MINOR` already answers "can this caller name the
code?" — and a 0.19 caller can. What this constant answers is "does *this
route* reach it?", because until 0.21 ``POST /v1/letters/{external_id}`` did
not: the published document documented no ``429`` on it, and a cap arriving
mid-letter was collapsed into the ``temporarily_unavailable`` every other
provider failure earns. Serving the cap there is a response that *moves* on a
route an already-published minor describes, and the only mechanism this
contract has for that is a minor.

**Which is why it is 0.21 rather than 0.20**, even though 0.20 is the minor
this work was specified against. 0.20 shipped first, for ``keyless_inference``
(#1938, the constant above), so by the time this landed 0.20 was itself an
already-published minor describing this path — and a consumer that negotiated
it for that field never agreed to a ``429`` on a letter. Reusing 0.20 would
have been exactly the move the paragraph above forbids, committed by the
change that wrote the paragraph.

It is **not** a second dialect. The downgrade runs through the same
:func:`~creek_mcp.httpapi.generation.served_error_code`, to the same code,
with the same envelope and the same advisory ``Retry-After`` the reflection
route has served since 0.19 — the datum that differs is when the route began
reaching the code, which is exactly what a since-minor is.
"""

INFERENCE_SOURCE_LOCAL: Final[str] = "local"
"""The answer came from a model whose dial never left the device (D1.11).

Published only for a provider that declares
:func:`~creek.classify.llm.providers.provider_egresses` ``False``, which today
is the on-device Ollama path. It is deliberately **not** published for a
backend that merely declines to be a readable cloud vendor: the attested
enclave is unreadable and still remote, so an enclave-routed answer carries no
``inference_source`` at all rather than this value (#1894).
"""

INFERENCE_SOURCE_POOL_CREEK: Final[str] = "pool:creek"
"""The answer came from a Creek-run shared inference pool (ADR-0016 O3)."""

_ATTESTED_POOL_PREFIX: Final[str] = "pool:attested:"
_REQUEST_KEY_PREFIX: Final[str] = "request_key:"

_VENDOR_SLUG: Final[str] = "[a-z0-9](?:[a-z0-9-]*[a-z0-9])?"
"""Every vendor name the two parameterised provenance values may carry.

Narrow on purpose. One half of each of those values comes from the Machine
environment or from a request header, so an unconstrained tail would publish
caller- or operator-supplied bytes in a response field, inside a colon-
separated value a consumer splits. A slug cannot carry a colon, a space or a
line break, so the value stays parseable and carries no prose.
"""


def attested_pool_source(vendor: str) -> str | None:
    """Return the provenance value for a vendor-attested pool, or ``None``.

    Args:
        vendor: The attesting vendor's short name, as the Machine environment
            names it.

    Returns:
        ``pool:attested:<vendor>``, or ``None`` when *vendor* is not a usable
        slug. ``None`` means the caller omits the field: an unlabelled answer
        is honest, where a label built from unvalidated bytes is not.
    """
    return _parameterised_source(_ATTESTED_POOL_PREFIX, vendor)


def request_key_source(vendor: str) -> str | None:
    """Return the provenance value for a writer's own request key, or ``None``.

    Args:
        vendor: The key's provider, one of
            :class:`~creek.classify.llm.request_key.REQUEST_KEY_PROVIDERS`.

    Returns:
        ``request_key:<vendor>``, or ``None`` when *vendor* is not a usable
        slug.
    """
    return _parameterised_source(_REQUEST_KEY_PREFIX, vendor)


def _parameterised_source(prefix: str, vendor: str) -> str | None:
    """Return *prefix* joined to *vendor*, or ``None`` when it would not match.

    Args:
        prefix: One of the two vendor-parameterised provenance prefixes.
        vendor: The vendor name offered.

    Returns:
        The composed value when it satisfies
        :data:`INFERENCE_SOURCE_PATTERN`, else ``None``. Checked against the
        published pattern itself rather than against a second copy of the
        rule, so the runtime value and the committed schema cannot disagree.
        A full match, because Python's ``$`` also matches before a trailing
        newline and the published ECMA-262 pattern's does not (#1923).
    """
    composed = f"{prefix}{vendor}"
    return composed if re.fullmatch(INFERENCE_SOURCE_PATTERN, composed) else None


CAPABILITY_SINCE_MINOR: Final[dict[Capability, str]] = {
    Capability.CAPABILITIES: _FOUNDING_MINOR,
    Capability.JOURNAL_UPSERT: _FOUNDING_MINOR,
    Capability.REFLECTIONS: _FOUNDING_MINOR,
    Capability.WHEEL: _FOUNDING_MINOR,
    Capability.UPLOAD: _UPLOAD_MINOR,
    Capability.DRIVE_CONNECTOR: _DRIVE_CONNECTOR_MINOR,
    Capability.PIPELINE: _PIPELINE_MINOR,
    Capability.VOICE_DRAFTS: _VOICE_DRAFTS_MINOR,
    Capability.JOURNAL_WITHDRAW: _JOURNAL_WITHDRAW_MINOR,
    Capability.LETTERS: _LETTERS_MINOR,
    Capability.AGENT_ACTIVITY: _AGENT_ACTIVITY_MINOR,
    Capability.READING_RECOMMENDATIONS: "0.25",
    Capability.EXPORT: _EXPORT_MINOR,
    Capability.VOICE_PROFILES: _VOICE_PROFILES_MINOR,
    Capability.PRAXIS: _PRAXIS_MINOR,
    Capability.STAND_IN_RESET: _STAND_IN_RESET_MINOR,
    Capability.ACCESS_LOG: ACCESS_LOG_SINCE_MINOR,
    Capability.UPLOAD_BUNDLE: UPLOAD_BUNDLE_SINCE_MINOR,
    Capability.COMPLETION_CHECKS: _COMPLETION_CHECKS_MINOR,
}
"""The contract minor each capability was first published at.

Total over :class:`Capability`, so no lookup can ``KeyError`` mid-request, and
pinned as total by a test — a capability added without an entry here would
otherwise be advertised to everyone including clients whose vendored contract
predates it.

**One table, two enforcement points, and that is the point.**
:mod:`creek_mcp.httpapi.capabilities` filters the advertised list with it, and
:func:`creek_mcp.httpapi.app._endpoint_for` refuses a route with it. Two
separate tables would drift into the worst of both readings: a capability
advertised but refused (a server calling itself a liar) or one refused but
reachable (an endpoint a client integrates against without ever having
negotiated it, which is the ``501``-stub hazard
:mod:`creek_mcp.httpapi.handlers` documents, one layer up).

Every value must be a served minor; nothing is ever *removed* from this table,
because :data:`SUPPORTED_CONTRACT_MINORS` only ever widens.
"""


def minor_at_least(declared: str, required: str) -> bool:
    """Return whether *declared* is at or above the *required* contract minor.

    Compared componentwise as integers, never as strings. Lexicographic order
    puts ``"0.10"`` below ``"0.8"``, so a string compare here would start
    hiding capabilities from the newest clients on the day the minor reaches
    double digits — a failure that cannot be caught by any test written before
    that day unless the comparison is right from the start.

    Args:
        declared: The caller's ``major.minor``, already checked for membership
            in :data:`SUPPORTED_CONTRACT_MINORS` by the caller of this
            function. Anything unparseable is treated as *below* every
            requirement, which fails closed.
        required: The minor being demanded, from :data:`CAPABILITY_SINCE_MINOR`.

    Returns:
        ``True`` when *declared* is at least *required*.
    """
    try:
        parsed = tuple(int(part) for part in declared.split("."))
    except ValueError:
        return False
    return parsed >= tuple(int(part) for part in required.split("."))


class CapabilitiesStatus(StrEnum):
    """Overall readiness reported by the capabilities handshake.

    Attributes:
        OK: The vault is present and this server can serve the contract.
        UNINITIALIZED: No vault has been scaffolded yet. Both version strings
            are still reported, so a client can always negotiate versions
            against a server whose vault does not exist.
        INCOMPATIBLE: The client's requested contract minor is not in
            :data:`SUPPORTED_CONTRACT_MINORS`.
    """

    OK = "ok"
    UNINITIALIZED = "uninitialized"
    INCOMPATIBLE = "incompatible"


class JournalAction(StrEnum):
    """What an idempotent write actually did — journal upsert or upload.

    ``UNCHANGED`` is a success, not an error: re-sending an unmodified entry is
    the steady state of a continuous sync, and a client must be able to tell it
    apart from a write without diffing content itself.

    Shared by :class:`JournalUpsertResponse` and :class:`UploadResponse` rather
    than duplicated under a second name. The three words are the same three
    :func:`creek_mcp.tools.upload._action_of` collapses an ingest tally into,
    and the ledger that decides them is one ledger. The name kept its
    ``Journal`` prefix through contract 0.8 because it is a **published schema
    component name**: Adepthood has vendored ``$defs/JournalAction`` since 0.2,
    and renaming it would break every consumer's schema validation to buy
    nothing a docstring cannot say.

    Attributes:
        CREATED: A new fragment was written.
        UPDATED: An existing fragment was updated in place.
        UNCHANGED: The content hash matched; nothing was written.
    """

    CREATED = "created"
    UPDATED = "updated"
    UNCHANGED = "unchanged"


class ReflectionStatus(StrEnum):
    """Outcome of a reflection request.

    Attributes:
        OK: At least one margin note was produced.
        EMPTY: The request succeeded and yielded no notes. Not an error.
        ESCALATE: The acute-distress guard fired; the response is a
            :class:`CareEscalationResponse` carrying
            :data:`creek.care.guardrail.CARE_SIGNAL` instead of model prose.
    """

    OK = "ok"
    EMPTY = "empty"
    ESCALATE = "escalate"


class NoteKind(StrEnum):
    """The seven margin-note kinds, mirroring the reflect tool's vocabulary.

    Kept in lock-step with :data:`creek_mcp.tools.reflect._ALLOWED_KINDS`,
    which is what the produced notes are actually constrained to; a wire enum
    that drifted from it would let a legitimate note fail validation on the way
    out.

    Attributes:
        FEAR: A named fear surfacing in the entry.
        GIFT: Something the writer is giving or has been given.
        LONGING: An unmet want the writing circles.
        PATTERN: A recurrence the writer has not named yet.
        REFRAME: The same material seen from another angle.
        TENSION: Two things the entry holds at once.
        VALUE: A commitment the entry reveals.
    """

    FEAR = "fear"
    GIFT = "gift"
    LONGING = "longing"
    PATTERN = "pattern"
    REFRAME = "reframe"
    TENSION = "tension"
    VALUE = "value"


class PraxisKind(StrEnum):
    """The five praxis types, mirroring the vault's own vocabulary.

    Kept in lock-step with :class:`creek.models.PraxisType`, which is what a
    ``04-Praxis/`` page's ``praxis_type`` is actually constrained to;
    :mod:`creek_mcp.compiled_pages` withholds any page naming something outside
    it, so a wire enum that drifted would refuse a legitimate page on the way
    out — or, worse, admit a hand-edited value the vault never sanctioned.
    ``tests/test_adepthood_contract_models.py`` pins the two lists equal.

    Attributes:
        COMMITMENT: A promise the writer has made.
        FRAMEWORK: A way of seeing they reuse.
        HABIT: Something done repeatedly, near-automatically.
        INSIGHT: A distilled realisation.
        PRACTICE: Something done deliberately and returned to.
    """

    COMMITMENT = "commitment"
    FRAMEWORK = "framework"
    HABIT = "habit"
    INSIGHT = "insight"
    PRACTICE = "practice"


class PraxisLifecycle(StrEnum):
    """The four praxis lifecycle statuses, mirroring :class:`creek.models.PraxisStatus`.

    Attributes:
        ACTIVE: Currently being practised.
        INTEGRATED: Absorbed; no longer needs deliberate attention.
        PROPOSED: Named but not yet taken up.
        RELEASED: Deliberately let go.
    """

    ACTIVE = "active"
    INTEGRATED = "integrated"
    PROPOSED = "proposed"
    RELEASED = "released"


class ThreadLifecycle(StrEnum):
    """The three thread statuses, mirroring :class:`creek.models.ThreadStatus`.

    Read from the ``02-Threads/`` subfolder a thread page lives in (#2127).

    Attributes:
        ACTIVE: A current that is still running.
        DORMANT: Quiet for now, not over.
        RESOLVED: A current that has run its course.
    """

    ACTIVE = "active"
    DORMANT = "dormant"
    RESOLVED = "resolved"


class ErrorCode(StrEnum):
    """The fifteen wire error codes: nine from 0.2, six added since 0.8.

    There is deliberately **no** ``care_escalation`` member: an escalation is a
    successful, 200-shaped :class:`CareEscalationResponse`, because a person in
    acute distress must not have their response swallowed by a client's error
    path.

    Attributes:
        UNAUTHENTICATED: No valid consumer credential accompanied the request.
        INVALID_REQUEST: The body does not satisfy the published schema.
        INCOMPATIBLE_VERSION: The requested contract minor is not served here.
        PRIVACY_REFUSED: The single answer for every vault-object non-answer.
            Above the ceiling, purged, orphaned, schema-invalid and deleted out
            of band all collapse to this one code with this one message.
        NOT_FOUND: A **routing** code only — no such endpoint or path on this
            server. Never emitted for a vault object. Emitting it for a
            fragment would reintroduce the existence oracle that #846 / #970 /
            #972 / #1090 collapsed: the difference between "no such id" and
            "not for you" is a corpus enumeration primitive.
        UNSUPPORTED_CAPABILITY: A published capability this server does not
            implement.
        UNSUPPORTED_SOURCE: The uploaded file's **extension** names a format
            Creek must not ingest as one document — a conversation export, an
            archive, a legacy binary Office file (#1526). A statement about
            the caller's own filename and nothing else, so it discloses
            nothing about the vault. Added at contract 0.8 (#1524), and
            reachable only on ``POST /v1/uploads``.
        UNAVAILABLE: The vault is absent or unreadable; a human must act.
        TEMPORARILY_UNAVAILABLE: A transient condition; backoff will clear it.
        RATE_LIMITED: The destination this call would have reached refused to
            admit it (ADR-0016 Decision 1 items 4 and 8). **Relayed, never
            minted**: this server keeps no hourly or in-flight counter, so the
            refusal is the shared pool's own ``429`` or one from whichever
            vendor the call reached — the writer's request key, or an
            operator's cloud key on a self-hosted vault. A cap, **not** an
            outage: it clears by waiting, which is the whole reason it is not
            ``temporarily_unavailable``. The two concurrency limits in front of
            every route are a different thing and still shed as
            ``temporarily_unavailable``. Added at contract 0.19 (#1894) and
            served only to callers declaring :data:`PROVENANCE_SINCE_MINOR` or
            later; an older caller receives ``temporarily_unavailable``, which
            is what it has always received for a shed request and the only
            spelling its vendored vocabulary has. Reachable on
            ``POST /v1/reflections`` from 0.19 and on
            ``POST /v1/letters/{external_id}`` from
            :data:`LETTER_RATE_LIMITED_SINCE_MINOR` (0.21) — **one** budget
            either way, and that much is provable here: both routes dial the
            single ``generation`` chokepoint, and the request this server sends
            the pool carries no route, verb or capability, so a per-route
            budget cannot exist even in principle. Whether the budget is scoped
            per vault or per account is a pool-side fact this contract does not
            publish.
        REQUEST_KEY_REJECTED: The vendor refused the writer's own
            request-scoped provider key (ADR-0015) with ``401``/``403``. A
            statement about the key the caller sent on this request and
            nothing else — never about the vault, the pool or the operator's
            key, whose refusal stays ``temporarily_unavailable``. Retrying with
            the same key fails the same way, so it is terminal: the writer
            must replace the key. Added at contract 0.28 and served only to
            callers declaring :data:`REQUEST_KEY_REJECTED_SINCE_MINOR` or
            later; an older caller receives ``temporarily_unavailable``, which
            is what it has always received for the same refusal. Reachable on
            ``POST /v1/reflections`` and ``POST /v1/letters/{external_id}``;
            the asynchronous classification pass reports the same fact as
            :attr:`JobFailureCode.REQUEST_KEY_REJECTED` (0.26) instead.
        INFERENCE_UNAVAILABLE: This vault has no inference route that can run
            the request: the embedding model cannot load and no pool is live
            (#2152). A narrower ``unavailable``: the vault itself is readable,
            and what is missing is a model. Final for this vault until its
            operator adds a model or a pool, so **do not resubmit**; a client
            should say the vault cannot do this yet, never that it will try
            again. Content-free: the model name, cache path and loader error
            stay in the operator log. Added at contract 0.41 and served only to
            callers declaring :data:`INFERENCE_UNAVAILABLE_SINCE_MINOR` or
            later; an older caller receives ``unavailable``, which is what it
            has always received for the same refusal. Reachable on the
            synchronous ``POST /v1/links`` stages; a durable job reports the
            same fact as :attr:`JobFailureCode.INFERENCE_UNAVAILABLE`.
        STALE_REVISION: A revisioned journal write was refused because the
            entry has already been written or withdrawn at that revision or a
            later one (#2233). Nothing was written. Content-free: it names
            neither the entry nor which of the two marks it met. **Do not
            resubmit** the same revision; it fails the same way. Added at
            contract 0.52 and reachable only by a caller that sent a
            ``revision``, which only a caller declaring
            :data:`JOURNAL_REVISION_SINCE_MINOR` or later may do.
        DOCUMENT_EXISTS: An upload sent with ``if_exists: "refuse"`` was
            refused because its ``external_id`` already holds a different
            document (#2308). Nothing was written; the vault still holds the
            first document, byte for byte. Content-free: it names neither the
            id nor the existing document. **Do not resubmit** the same bytes
            under the same id with ``refuse``; it fails the same way. Ask the
            writer, then send again with ``replace`` or under a new id. Added
            at contract 0.57 and reachable only by a caller that sent
            ``if_exists``, which only a caller declaring
            :data:`UPLOAD_IF_EXISTS_SINCE_MINOR` or later may do.
        INTERNAL_ERROR: An unexpected server fault.
    """

    UNAUTHENTICATED = "unauthenticated"
    INVALID_REQUEST = "invalid_request"
    INCOMPATIBLE_VERSION = "incompatible_version"
    PRIVACY_REFUSED = "privacy_refused"
    NOT_FOUND = "not_found"
    UNSUPPORTED_CAPABILITY = "unsupported_capability"
    UNSUPPORTED_SOURCE = "unsupported_source"
    UNAVAILABLE = "unavailable"
    TEMPORARILY_UNAVAILABLE = "temporarily_unavailable"
    RATE_LIMITED = "rate_limited"
    REQUEST_KEY_REJECTED = "request_key_rejected"
    INFERENCE_UNAVAILABLE = "inference_unavailable"
    STALE_REVISION = "stale_revision"
    DOCUMENT_EXISTS = "document_exists"
    INTERNAL_ERROR = "internal_error"


class RetryDisposition(StrEnum):
    """What a client should do about an error, decided by the code alone.

    Attributes:
        TERMINAL: Never retry this ``(endpoint, identifier)`` pair. The answer
            will not change on its own.
        RETRY_AFTER_OPERATOR_ACTION: A human must act first; backoff alone will
            never clear it.
        RETRY_WITH_BACKOFF: Transient. Retry with exponential backoff.
    """

    TERMINAL = "terminal"
    RETRY_AFTER_OPERATOR_ACTION = "retry_after_operator_action"
    RETRY_WITH_BACKOFF = "retry_with_backoff"


# --------------------------------------------------------------------------
# Error tables — each total over ErrorCode
# --------------------------------------------------------------------------

ERROR_STATUS: Final[dict[ErrorCode, int]] = {
    ErrorCode.UNAUTHENTICATED: 401,
    ErrorCode.INVALID_REQUEST: 422,
    ErrorCode.INCOMPATIBLE_VERSION: 409,
    ErrorCode.PRIVACY_REFUSED: 403,
    ErrorCode.NOT_FOUND: 404,
    ErrorCode.UNSUPPORTED_CAPABILITY: 501,
    ErrorCode.UNSUPPORTED_SOURCE: 415,
    ErrorCode.UNAVAILABLE: 503,
    ErrorCode.TEMPORARILY_UNAVAILABLE: 503,
    ErrorCode.RATE_LIMITED: 429,
    ErrorCode.REQUEST_KEY_REJECTED: 424,
    ErrorCode.INFERENCE_UNAVAILABLE: 503,
    ErrorCode.STALE_REVISION: 409,
    ErrorCode.DOCUMENT_EXISTS: 409,
    ErrorCode.INTERNAL_ERROR: 500,
}
"""HTTP status for each wire error code.

Total over :class:`ErrorCode`, so no dispatch path can ``KeyError`` while
building a response. As prose: 401 Unauthorized, 422 Unprocessable Content, 409
Conflict, 403 Forbidden, 404 Not Found, 501 Not Implemented, 415 Unsupported
Media Type, 503 Service Unavailable (three times — the two original 503s
differ only in retry disposition, which is the distinction that actually
matters to a client), 429 Too Many Requests, 424 Failed Dependency and 500
Internal Server Error.

``INFERENCE_UNAVAILABLE`` (contract 0.41, #2152) is the third ``503`` and
deliberately not a status of its own: it is ``UNAVAILABLE`` said more
precisely, with the same disposition, and the caller below 0.41 that is served
``unavailable`` for it must receive the same status line it always did.

``STALE_REVISION`` (contract 0.52, #2233) is a second ``409``: the request
conflicts with the entry's revision state, as ``INCOMPATIBLE_VERSION`` conflicts
with the server's version window. Sharing the status adds none to the document.

``DOCUMENT_EXISTS`` (contract 0.57, #2308) is a third ``409``: the upload
conflicts with the document already held under its id. Again no status moves.

``415`` is the one status contract 0.8 added to the published set, and it is a
status of its own rather than a second ``422`` on purpose: the OpenAPI document
carries one response object per status, so a code sharing ``422`` with
``INVALID_REQUEST`` could not be documented at all — and, more to the point, a
client's generic "fix your JSON and retry" handling is exactly the wrong
handling for "this file format is never going to work".

``429`` is the one status contract 0.19 added, and the reasoning is 415's
exactly: a client's "the service is briefly down" handling is the wrong
handling for "you are over your own cap", and a code sharing ``503`` with
``TEMPORARILY_UNAVAILABLE`` could not be documented at all, because the
OpenAPI document carries one response object per status.

``424`` is the one status contract 0.28 added, for
:attr:`ErrorCode.REQUEST_KEY_REJECTED`, and the same reasoning picks it. It
cannot share ``503``: that is ``TEMPORARILY_UNAVAILABLE``'s, and "briefly
unable, retry" is precisely the advice a rejected key must not be given. It
cannot be ``401`` or ``403`` either, because both are taken —
``UNAUTHENTICATED`` and ``PRIVACY_REFUSED`` — and either would also misstate
*whose* credential failed: the caller's consumer token was accepted. ``502``
would read as a gateway fault a client retries. ``424 Failed Dependency``
(RFC 4918 §11.4) says what happened: this request failed because the request
it depended on — the vendor call made with the writer's key — failed.

``PRIVACY_REFUSED`` is 403 rather than 404 on purpose. 404 would be the very
oracle :attr:`ErrorCode.NOT_FOUND` is fenced off to avoid: a caller able to
distinguish "absent" from "forbidden" can enumerate the corpus.
"""

ERROR_MESSAGES: Final[dict[ErrorCode, str]] = {
    ErrorCode.UNAUTHENTICATED: "the request carried no valid consumer credential",
    ErrorCode.INVALID_REQUEST: "the request does not satisfy the published schema",
    ErrorCode.INCOMPATIBLE_VERSION: "the requested contract minor is not served here",
    ErrorCode.PRIVACY_REFUSED: GENERIC_ABOVE_CEILING_REASON,
    # Phrased about the ROUTE, never about a resource. "the requested resource
    # does not exist" would read as a statement about a vault object on a path
    # carrying {external_id} — and a 404 a caller could distinguish from a 403
    # over a vault object is the existence oracle #846/#970/#972/#1090
    # collapsed.
    ErrorCode.NOT_FOUND: "no such endpoint on this server",
    ErrorCode.UNSUPPORTED_CAPABILITY: "this capability is not implemented here",
    # Phrased about the FORMAT, never about the file, and it carries the
    # remedy rather than only the refusal — a refusal that does not say what
    # to do instead is one the caller retries verbatim. It is one constant
    # covering all three refused families (#1526's conversation exports,
    # archives and legacy binary Office documents) precisely so that it can
    # stay a constant: a per-extension message would have to be selected at
    # render time, and the moment `error_response` can be handed a message it
    # is a place caller — or vault — material eventually gets interpolated.
    ErrorCode.UNSUPPORTED_SOURCE: (
        "this file format cannot be ingested as one document: unpack a "
        "conversation export or archive and run `creek ingest --type "
        "<chatgpt|claude|discord|substack> --input <dir>`, or re-save a "
        "legacy Office document as .docx, .xlsx or .pptx"
    ),
    ErrorCode.UNAVAILABLE: "the vault is not available to serve this request",
    ErrorCode.TEMPORARILY_UNAVAILABLE: "the service is briefly unable to answer",
    # About the cap and nothing else. Not how many calls are in flight, not
    # what the cap is, not when it resets: a refusal that quantified the
    # vault's own recent model use would be a usage oracle on a shared pool,
    # and the retry hint is the advisory ``Retry-After`` header's job.
    ErrorCode.RATE_LIMITED: "this vault is over its model-call allowance",
    # About the key and nothing else. Not the vendor's own error text, not the
    # status it answered, and never any part of the key: the redaction that
    # keeps the key out of the log keeps it out of the wire too.
    ErrorCode.REQUEST_KEY_REJECTED: (
        "the writer's own provider key was refused by its vendor"
    ),
    # About the capability and nothing else: not which model, not where it
    # was looked for, not what the loader or the vendor said.
    ErrorCode.INFERENCE_UNAVAILABLE: (
        "this vault has no model available to run this request"
    ),
    # About the revision and nothing else: not the entry, not whether it was
    # written or withdrawn, not the revision the vault holds.
    ErrorCode.STALE_REVISION: (
        "this entry has already been written or withdrawn at this revision or later"
    ),
    # About the id's state and nothing else: not the id, not a filename, not
    # a hash, not which bytes differ.
    ErrorCode.DOCUMENT_EXISTS: (
        "a different document is already held under this upload id"
    ),
    ErrorCode.INTERNAL_ERROR: "the server failed to complete this request",
}
"""The one message per error code, and the only text an envelope may carry.

Constants, never templates. None contains a ``{`` or a ``%s``, which is the
property a test pins: a message with a format placeholder is a message someone
will eventually interpolate caller — or resolved vault — material into, and
that is how a refusal starts ranking content the caller was never admitted to.

:attr:`ErrorCode.PRIVACY_REFUSED` is bound to
:data:`creek_mcp.read_gate.GENERIC_ABOVE_CEILING_REASON` by import, never by a
copy of its text. A copied string drifts, and a drifted refusal reason is a
tier-classification oracle: the whole point of that constant is that it reads
identically for every tier above every ceiling.
"""

RETRY_POLICY: Final[dict[ErrorCode, RetryDisposition]] = {
    ErrorCode.UNAUTHENTICATED: RetryDisposition.TERMINAL,
    ErrorCode.INVALID_REQUEST: RetryDisposition.TERMINAL,
    ErrorCode.INCOMPATIBLE_VERSION: RetryDisposition.TERMINAL,
    ErrorCode.PRIVACY_REFUSED: RetryDisposition.TERMINAL,
    ErrorCode.NOT_FOUND: RetryDisposition.TERMINAL,
    ErrorCode.UNSUPPORTED_CAPABILITY: RetryDisposition.TERMINAL,
    ErrorCode.UNSUPPORTED_SOURCE: RetryDisposition.TERMINAL,
    ErrorCode.UNAVAILABLE: RetryDisposition.RETRY_AFTER_OPERATOR_ACTION,
    ErrorCode.TEMPORARILY_UNAVAILABLE: RetryDisposition.RETRY_WITH_BACKOFF,
    ErrorCode.RATE_LIMITED: RetryDisposition.RETRY_WITH_BACKOFF,
    ErrorCode.REQUEST_KEY_REJECTED: RetryDisposition.TERMINAL,
    ErrorCode.INFERENCE_UNAVAILABLE: RetryDisposition.RETRY_AFTER_OPERATOR_ACTION,
    ErrorCode.STALE_REVISION: RetryDisposition.TERMINAL,
    ErrorCode.DOCUMENT_EXISTS: RetryDisposition.TERMINAL,
    ErrorCode.INTERNAL_ERROR: RetryDisposition.RETRY_WITH_BACKOFF,
}
"""Retryability, keyed on the code alone — the #1082 answer.

**Why ``PRIVACY_REFUSED`` is ``TERMINAL``.** ``creek classify`` is
escalate-only: a fragment's tier can rise to ``intimate`` but never fall back.
A remote consumer is capped at ``ceiling=personal`` by
:data:`creek_mcp.policy.REMOTE_ADMITTED_CEILINGS`. So once the fragment behind
an ``external_id`` has reached ``intimate``, no remote consumer can ever send
that id again — not even an unchanged, idempotent re-sync, because the ceiling
gate sits *above* the content-hash compare in ``write_fragment_idempotent`` and
therefore refuses before the "nothing changed" shortcut is ever reached. A
client that treats this as transient loops forever on an entry it can never
deliver. The correct behaviour is to mark that ``(endpoint, identifier)`` pair
terminal and escalate to a local operator, who is not subject to the remote
cap.

**And a client must not infer a tier from it.** The refusal deliberately blurs
"above your ceiling" with "unresolvable" — purged, orphaned, schema-invalid,
deleted out of band. Reading ``TERMINAL`` as "therefore intimate" reconstructs
exactly the bit the blur exists to withhold.

**Why ``REQUEST_KEY_REJECTED`` is ``TERMINAL``.** The same key fails the same
way on every attempt, so a resend of this request can only spend another vendor
call and is never answered differently. Not ``RETRY_AFTER_OPERATOR_ACTION``
either: the operator cannot fix a writer's key. The one remedy is the writer
sending a different key, which is a different request, so the client should
stop and ask the writer rather than back off.

**Why a table and not a field.** Retryability is carried by this static table,
keyed on the code, and never by a per-response ``retryable`` boolean. A
computed field is an open invitation to refine it — "this privacy refusal is
retryable, that one is not" — and a disposition that varies *within* one code
is a one-bit oracle wearing a helpful-ergonomics hat.

If a content-hash carve-out for the unchanged-resend case ever lands, that is a
contract change with a minor bump, not a quiet relabelling of this entry.
"""


# --------------------------------------------------------------------------
# Bounds
# --------------------------------------------------------------------------

_MIN_COUNT: Final[int] = 0
"""Lower bound for every tally on the wire; a count is never negative."""

_MIN_SHARE: Final[float] = 0.0
"""Lower bound for a proportion."""

_MAX_SHARE: Final[float] = 1.0
"""Upper bound for a proportion."""

_MIN_NOTES: Final[int] = 1
"""Fewest margin notes a reflection request may ask for."""

_MAX_NOTES: Final[int] = 10
"""Most margin notes a reflection request may ask for."""

_DEFAULT_WIRE_MAX_NOTES: Final[int] = 3
"""Notes returned when a ``/v1`` request does not say, so a bare request is total.

Deliberately **half** :data:`creek_mcp.tools.reflect._DEFAULT_MAX_NOTES` (6),
and named differently so the two are not mistaken for one constant that has
drifted. The tool default serves a local agent caller reading a whole
reflection; the wire default serves a mobile client rendering margin notes
beside an entry, where six notes is more than the surface can show and each
one costs model tokens. A ``/v1`` caller that wants the tool's default asks
for it explicitly — ``max_notes`` is published, bounded and required to be in
``[1, 10]``, so the difference is visible in the contract rather than hidden
in a default.
"""

_MIN_CARE_RESOURCES: Final[int] = 1
"""A care signal with no resources would dead-end the person reading it."""

_MAX_RELATED_PRAXIS: Final[int] = 3
"""Published ceiling on :attr:`ReflectionResponse.related_praxis` (#873)."""

_MAX_RELATED_THREADS: Final[int] = 2
"""Published ceiling on every ``related_threads`` list (#2127).

Restated for the reason :data:`_MAX_RELATED_EDDIES` is, and pinned to
:data:`creek_mcp.compiled_pages.MAX_RELATED_THREADS` by the same test.
"""

_MAX_RELATED_EDDIES: Final[int] = 2
_MAX_LETTER_PAST_NOTES: Final[int] = 3
"""Published ceiling on :attr:`ReflectionResponse.related_eddies` (#873).

Restated here rather than imported from
:mod:`creek_mcp.compiled_pages`, because this module is deliberately
declarative — it opens no file and imports no vault reader (#1079) — and that
producer module reaches the filesystem. The two are pinned equal by
``test_the_published_related_bounds_match_the_producer`` in
``tests/test_adepthood_contract_models.py``, so the restatement cannot drift
into a schema that promises a bound the producer does not keep.
"""

MAX_EXTERNAL_ID_CHARS: Final[int] = 512
"""Inclusive upper bound on a consumer-supplied ``external_id``.

Generous enough for any namespaced consumer id — the published example is 38
characters — and small enough that the id cannot become a payload.
:func:`creek_mcp.staged_names.safe_stem` accepts literally any string and
truncates only the *readable slug* to 80 characters before appending a digest
of the whole raw id, so without a bound here an unbounded id would be accepted,
stored and echoed back at full length.

Declared in this framework-free module, and imported by
:mod:`creek_mcp.httpapi.journal` rather than restated there, because both write
surfaces have to mean the same thing by "an id that can serve as an idempotency
key": the journal route takes it as a URL path segment and the upload route as
a JSON field, and two bounds would let the same id be addressable through one
and not the other.
"""

MAX_LETTER_CHARS: Final[int] = 10_000
"""Inclusive upper bound on a vault-written letter, in characters.

Equal to Adepthood's own ``ESSAY_MAX``, so a letter Creek returns is never one
the consumer has to truncate before caching. The producer
(:mod:`creek_mcp.tools.letter`) caps the model's output to this bound.
"""

MAX_LETTER_NOTE_CHARS: Final[int] = 2_000
"""Inclusive upper bound on the margin note a letter expands.

A margin note is one or two sentences; the bound keeps the field a note rather
than a second entry body.
"""

LETTER_NOTE_KIND_PATTERN: Final[str] = r"^[a-z][a-z-]{0,31}$"
"""What a margin-note kind may look like on the wire: a short lowercase token."""

MAX_COURSE_NOTES: Final[int] = 80
"""The most pieces of a course one letter may bring: a map of ten frequencies
by six phases, with room for one more about each frequency (#2531)."""

MAX_COURSE_NOTE_CHARS: Final[int] = 1_200
"""The most text one piece of a course may hold (#2531)."""

MAX_BUNDLE_MEMBERS: Final[int] = 500
"""Most members one ``POST /v1/upload-bundles`` may declare (#2309).

Sized so a bundle of small notes finishes inside the route's soft time budget
on a small Machine, and so the declared list stays a small part of the body.
"""

MAX_BUNDLE_PATH_CHARS: Final[int] = 1024
"""Longest member ``path`` a bundle may declare: a ZIP entry name, folders and all."""

MAX_FILENAME_CHARS: Final[int] = 255
"""Inclusive upper bound on the uploaded ``filename``.

The classical POSIX single-component limit. Only the extension is ever trusted
— :func:`creek_mcp.staged_names.safe_suffix` truncates that, and the staged
name is built from the ``external_id``, never from this string — so the bound
is not protecting a filesystem call. It is protecting the audit log and the
wire from a caller who discovers that "filename" is an unbounded free-text
field nobody reads.
"""

_MAX_REDIRECT_URI_CHARS: Final[int] = 2048
"""Inclusive upper bound on a Drive-authorization ``redirect_uri`` (#1568).

The de-facto URL ceiling every browser and proxy already enforces. Like
:data:`MAX_FILENAME_CHARS` it is not protecting a downstream call — the URI is
parsed, never dereferenced by this server — it is protecting the audit log and
the store from an unbounded caller-supplied string.
"""

_MAX_AUTHORIZATION_CODE_CHARS: Final[int] = 2048
"""Inclusive upper bound on a relayed OAuth authorization code (#1568).

Google's codes are a few hundred characters. The bound exists so a caller
cannot use the exchange body as an unbounded write channel into a request this
server has to buffer and log around.
"""

_REDIRECT_URI_SCHEME: Final[str] = "https"
"""The only redirect scheme a Drive authorization may be issued for.

Not a preference. The authorization code travels back to the caller over this
URI, and that code plus the client secret this host holds is a Drive
credential; over plain ``http`` it would cross the network in the clear.
"""


# --------------------------------------------------------------------------
# Models
# --------------------------------------------------------------------------


class ErrorEnvelope(_WireModel):
    """The one error shape on ``/v1``: three fields, and never a fourth.

    It echoes nothing. Not the request body, not the resolved tier, not the
    identifier that was probed. Everything a caller needs in order to act is in
    :data:`ERROR_STATUS` and :data:`RETRY_POLICY`, both keyed on :attr:`code`
    alone; everything else they might want is something this server must not
    tell them.

    Attributes:
        code: The closed wire code. Look up HTTP status, human message and
            retry disposition from it.
        message: A constant drawn from :data:`ERROR_MESSAGES`. Never composed
            from request or vault material.
        request_id: A server-generated correlation id for the operator's logs.
            Opaque to the client, and derived from nothing the caller sent.
    """

    code: ErrorCode = Field(description="Closed wire error code.")
    message: str = Field(description="Constant message from ERROR_MESSAGES.")
    request_id: str = Field(description="Server-generated correlation id.")


class TierModel(_WireModel):
    """What the server promises about privacy tiers, advertised up front.

    Attributes:
        ceilings: Every ceiling this surface admits — the two members of
            :class:`WireTierCeiling`, in ascending breadth.
        default: The ceiling applied when a caller declares none. Pinned to
            ``open``, the most restrictive value, so an omitted ceiling can
            only ever fail closed.
        intimate_never_egresses: ``Literal[True]``. A promise, not a flag: the
            schema admits no other value, so a server cannot advertise the
            opposite and a client need not branch on it. Its scope is every
            ceiling-governed read. Since contract 0.27 (#2033) it has one
            stated exception: ``GET /v1/export``, which is not
            ceiling-governed and is served only to the vault's sole
            configured consumer — the owner taking their own content back.
    """

    ceilings: list[WireTierCeiling] = Field(
        description="Tier ceilings this surface admits.",
    )
    default: Literal[WireTierCeiling.OPEN] = Field(
        description="Ceiling applied when the caller declares none.",
    )
    intimate_never_egresses: Literal[True] = Field(
        description=(
            "Standing promise that intimate content never egresses through a "
            "ceiling-governed read. The one exception is the owner-only "
            "export, GET /v1/export, since contract 0.27."
        ),
    )


class VaultState(_WireModel):
    """Whether a vault exists behind this server.

    Deliberately one boolean. Anything richer — fragment counts, last-write
    timestamps, initialisation progress — is a measurement of the corpus, and
    the handshake is reachable before any tier gate has run.

    Attributes:
        available: ``True`` when a scaffolded vault is readable.
    """

    available: bool = Field(description="True when a scaffolded vault is readable.")


class RequestKeyProvider(StrEnum):
    """A vendor a writer may bring their own key for (ADR-0015, #1873).

    Mirrors :data:`creek.classify.llm.request_key.REQUEST_KEY_PROVIDERS`, pinned
    equal by a test: this module stays framework- and pipeline-free, so it does
    not import that one.

    Attributes:
        ANTHROPIC: An Anthropic API key.
        OPENAI: An OpenAI API key.
    """

    ANTHROPIC = "anthropic"
    OPENAI = "openai"


class AgentMcpDiscovery(_WireModel):
    """The public MCP resource and issuer this allocation actually serves.

    These are endpoint identifiers, never credentials, paths or vault content.
    Strings stay verbatim because OAuth audience and issuer checks use exact
    equality rather than URL normalization. Literal IPs must be global, and
    reserved local hostnames are refused without performing DNS lookups.

    Attributes:
        resource: The configured public HTTPS MCP resource, ending in ``/mcp``.
        authorization_server: The configured HTTPS token issuer.
    """

    resource: str = Field(
        min_length=1,
        max_length=AGENT_MCP_URL_MAX_CHARS,
        pattern=_AGENT_MCP_URL_PATTERN,
        description="Verbatim public HTTPS MCP resource URL, ending in /mcp.",
    )
    authorization_server: str = Field(
        min_length=1,
        max_length=AGENT_MCP_URL_MAX_CHARS,
        pattern=_AGENT_MCP_URL_PATTERN,
        description="Verbatim public HTTPS OAuth authorization-server issuer.",
    )

    @field_validator("resource", "authorization_server")
    @classmethod
    def _clean_https_url(cls, value: str) -> str:
        """Keep a clean absolute HTTPS URL without normalizing its spelling.

        Args:
            value: The configured endpoint identifier.

        Returns:
            The original value.

        Raises:
            ValueError: For a local host, invalid port, credentials, query or
                fragment. The static message never echoes the configured URL.
        """
        try:
            parsed = urlsplit(value)
            valid = (
                parsed.scheme == "https"
                and parsed.hostname is not None
                and _public_agent_host(parsed.hostname)
                and parsed.username is parsed.password is None
                and not parsed.query
                and not parsed.fragment
                and parsed.port != 0
            )
        except ValueError:
            valid = False
        if not valid:
            msg = "agent MCP endpoints must be clean absolute HTTPS URLs"
            raise ValueError(msg)
        return value

    @field_validator("resource")
    @classmethod
    def _mcp_path(cls, value: str) -> str:
        """Require the one MCP path the server actually mounts.

        Args:
            value: The validated resource URL.

        Returns:
            The original value.

        Raises:
            ValueError: Unless the resource path is exactly ``/mcp``, or one
                managed allocation's ``/a/<slug>/mcp`` (#2002).
        """
        if not is_resource_path(urlsplit(value).path):
            msg = "agent MCP resource must end in /mcp"
            raise ValueError(msg)
        return value


class CapabilitiesResponse(_WireModel):
    """The handshake: versions, vault readiness and the capability list.

    Safe to call before anything else, including against an uninitialised vault
    — which is why both version strings are required regardless of
    :attr:`status`. A client must always be able to read the version off a
    server whose vault does not exist yet, or version negotiation would need a
    vault to negotiate about.

    Attributes:
        status: Overall readiness.
        contract_version: :data:`creek_mcp.contract.CONTRACT_VERSION`.
        contract_minor: The ``major.minor`` this response speaks.
        supported_contract_minors: Every minor still served here.
        ontology_version: :data:`creek_mcp.contract.ONTOLOGY_VERSION` — the
            shared frequency/phase vocabulary. A mismatch means "renegotiate".
        vault: Vault readiness.
        tier_model: The standing tier promise.
        capabilities: The capabilities actually served. Empty on an
            uninitialised vault.
        request_key_providers: The vendors whose writer-supplied key this vault
            will spend on OPEN and PERSONAL model calls, sent per request in
            ``X-Creek-Provider`` and ``X-Creek-Provider-Key``. Empty on a
            self-connected vault, which ignores request keys. Since contract
            0.18, and omitted for a caller declaring an earlier minor.
        inference_pool: Whether this vault answers its model calls from the
            shared confidential inference pool (ADR-0016). ``False`` on a
            vault that runs its own model. Published so a consumer can detect
            the route *before* dialling rather than inferring it from the
            first answer's ``inference_source``. Since contract 0.19, and
            omitted for a caller declaring an earlier minor.
        keyless_inference: ``False`` when a model call carrying no writer key
            is certain to be refused here before any model is dialled: a
            managed vault with no shared pool pinned. ``True`` when such a
            call may be attempted. A consumer reading ``False`` should ask
            the writer for their key instead of charging for a pass that
            cannot run. Since contract 0.20, and omitted for a caller
            declaring an earlier minor.
        agent_mcp: The OAuth MCP connection this allocation actually serves,
            or ``None`` for a legacy, unmounted or unrouted allocation. Since
            contract 0.24, and omitted for an earlier declared minor.
        embedding_request_key_providers: The vendors whose writer-supplied key
            ``POST /v1/links`` will embed OPEN and PERSONAL fragment titles
            with when no shared pool answers: ``openai`` on a managed vault
            (Anthropic publishes no embeddings API), empty on a self-connected
            vault. Since contract 0.46, and omitted for a caller declaring an
            earlier minor.
        journal_revisions: ``True``: journal writes and withdrawals honour a
            per-entry ``revision`` and refuse a stale write
            ``stale_revision`` (#2233). Since contract 0.52, and omitted for a
            caller declaring an earlier minor.
    """

    status: CapabilitiesStatus = Field(description="Overall server readiness.")
    contract_version: str = Field(description="Full semantic contract version.")
    contract_minor: str = Field(description="The major.minor spoken here.")
    supported_contract_minors: list[str] = Field(
        description="Every contract minor this server still serves.",
    )
    ontology_version: str = Field(
        description="Shared APTITUDE frequency / Wavelength phase vocabulary.",
    )
    vault: VaultState = Field(description="Vault readiness.")
    tier_model: TierModel = Field(description="Standing privacy-tier promise.")
    capabilities: list[Capability] = Field(
        description="Capabilities served; empty on an uninitialised vault.",
    )
    request_key_providers: list[RequestKeyProvider] | None = Field(
        default=None,
        description=(
            "Vendors whose writer-supplied request key this vault will use for "
            "open and personal model calls; empty when request keys are "
            "ignored. Since contract 0.18."
        ),
    )
    embedding_request_key_providers: list[RequestKeyProvider] | None = Field(
        default=None,
        description=(
            "Vendors whose writer-supplied request key POST /v1/links will "
            "embed with when no pool answers; empty when request keys are "
            "ignored. Since contract 0.46."
        ),
    )
    inference_pool: bool | None = Field(
        default=None,
        description=(
            "Whether model calls are answered from the shared inference pool. "
            "Since contract 0.19."
        ),
    )
    keyless_inference: bool | None = Field(
        default=None,
        description=(
            "False when a model call without a writer's request key is "
            "refused before any model is dialled; true when one may be "
            "attempted. Since contract 0.20."
        ),
    )
    agent_mcp: AgentMcpDiscovery | None = Field(
        default=None,
        description=(
            "The public OAuth MCP resource and issuer actually served by this "
            "allocation, or null when unavailable. Since contract 0.24."
        ),
    )
    journal_revisions: bool | None = Field(
        default=None,
        description=(
            "True: journal writes and withdrawals honour a per-entry revision "
            "and refuse a stale write. Since contract 0.52."
        ),
    )


class JournalUpsertRequest(_WireModel):
    """An idempotent journal write from a remote consumer.

    Attributes:
        content: The entry body. Whitespace-only is refused rather than
            written: an empty fragment is indistinguishable from a corrupted
            one once it is in the vault, and it would still consume an
            ``external_id``.
        timestamp: Optional client-supplied entry time. Omitted means "the
            server stamps it", so a client with no reliable clock is still a
            valid client.
        tier: The tier to create the entry at. Typed
            :class:`WireTierCeiling`, so ``intimate`` is not expressible — a
            remote consumer cannot even *ask* for an intimate write.
        revision: The entry's per-entry revision, rising with every write
            and withdrawal the consumer makes of it, or absent (#2233). A
            revisioned write at or below the revision the entry was last
            written or withdrawn at is refused ``409 stale_revision`` and
            writes nothing; an absent one is served as before. A JSON integer
            from 1 to :data:`MAX_JOURNAL_REVISION`, never a string or a
            boolean. Served from :data:`JOURNAL_REVISION_SINCE_MINOR`.
    """

    content: str = Field(description="Entry body; must not be blank.")
    timestamp: str | None = Field(
        default=None,
        description="Optional client-supplied entry time.",
    )
    tier: WireTierCeiling = Field(description="Tier to create the entry at.")
    revision: int | None = Field(
        default=None,
        strict=True,
        ge=1,
        le=MAX_JOURNAL_REVISION,
        description=(
            "Per-entry revision; a write at or below the entry's last written "
            "or withdrawn revision is refused stale_revision. Since 0.52."
        ),
    )

    @field_validator("content")
    @classmethod
    def _reject_blank_content(cls, value: str) -> str:
        """Refuse whitespace-only content.

        Args:
            value: The submitted entry body.

        Returns:
            *value* unchanged when it carries a non-space character.

        Raises:
            ValueError: When *value* is empty or whitespace-only.
        """
        if not value.strip():
            raise ValueError("content must not be blank")
        return value


class JournalUpsertResponse(_WireModel):
    """The result of an idempotent journal write.

    Attributes:
        status: Always ``"ok"``. Failure is an :class:`ErrorEnvelope`.
        tier_ceiling: The ceiling the call was served under — the caller's own
            declared value, echoed for correlation.
        external_id: The consumer-side identity of the entry, unchanged.
        fragment_id: The vault-side identity now backing it.
        action: Whether the write created, updated, or changed nothing.
        tier: The tier the entry was created at. Not expressible as
            ``intimate``, for the same reason as on the request.
        warnings: Content-free operator advisories this write produced, and
            absent entirely when there were none (#1372). Optional rather
            than an always-present empty list on purpose: ``_WireModel`` is
            ``extra="forbid"`` and this server still serves contract minors
            0.2, 0.3 and 0.4, so an unconditional key would put an
            unnegotiated field in every ``200`` those clients receive. Paired
            with ``exclude_none`` at the dump, the quiet write stays
            byte-identical to what it was before this field existed. Every
            entry is proven free of vault content at the producer — see
            :attr:`creek.ingest.pipeline.IngestRunResult.ceiling_safe_warnings`
            — so nothing here varies with the caller's ceiling.
    """

    status: Literal["ok"] = Field(description="Always ok; failure is an error.")
    tier_ceiling: WireTierCeiling = Field(description="Ceiling the call ran at.")
    external_id: str = Field(description="Consumer-side entry identity.")
    fragment_id: str = Field(description="Vault-side fragment identity.")
    action: JournalAction = Field(description="Created, updated, or unchanged.")
    tier: WireTierCeiling = Field(description="Tier the entry was created at.")
    warnings: list[str] | None = Field(
        default=None,
        description=(
            "Content-free operator advisories this write produced; absent when none."
        ),
    )


class JournalWithdrawResponse(_WireModel):
    """Confirmation that one consumer-scoped journal identity was withdrawn.

    The shape deliberately omits both consumer and external identity. A caller
    withdrawing an absent id, an already-withdrawn id, or text that belongs to
    another configured consumer receives the same three bounded facts.
    """

    status: Literal["ok"] = Field(description="Always ok; failure is an error.")
    tier_ceiling: WireTierCeiling = Field(description="Ceiling the call ran at.")
    action: Literal["withdrawn"] = Field(description="Always withdrawn.")


class JournalWithdrawQuery(_WireModel):
    """The query string ``DELETE /v1/journal-entries/{external_id}`` accepts.

    Attributes:
        revision: The entry's revision at withdrawal, or absent (#2233). A
            revisioned withdrawal records a durable tombstone, per consumer
            and entry, that refuses any later write at or below it; it erases
            the entry whatever its value. Spelled as
            :data:`JOURNAL_REVISION_PATTERN`, at most
            :data:`MAX_JOURNAL_REVISION`, and given once. Served from
            :data:`JOURNAL_REVISION_SINCE_MINOR`.
    """

    revision: int | None = Field(
        default=None,
        ge=1,
        le=MAX_JOURNAL_REVISION,
        description=(
            "Per-entry revision; records a tombstone refusing any later write "
            "at or below it. Since 0.52."
        ),
    )


class VoiceDraftAttribution(_WireModel):
    """The fixed attribution of every remotely stored Voice Draft.

    All three fields are literals with defaults, so a producer can construct
    the one valid value with no caller input and a consumer cannot mistake an
    AI-authored draft for owner voice.
    """

    author: Literal["ai"] = Field(
        default="ai",
        description="Always AI; owner authorship is inexpressible.",
    )
    author_slug: Literal["ai-as-user"] = Field(
        default="ai-as-user",
        description="Reserved Creek other-author namespace.",
    )
    voice_weight: Literal[0] = Field(
        default=0,
        description="Always zero; the draft never trains the owner's voice.",
    )


class VoiceDraftUpsertRequest(_WireModel):
    """An AI-authored draft to persist under the path's external id.

    Attributes:
        content: Persisted model-authored markdown. Blank content is refused.
        title: Optional operator-safe title. Omission uses a content-free
            placeholder rather than deriving a filename from protected prose.
        tier: The source entry's tier. ``intimate`` is unrepresentable on the
            remote wire, so an intimate entry must use the delete route.
    """

    content: str = Field(description="AI-authored markdown; must not be blank.")
    title: str | None = Field(
        default=None,
        max_length=MAX_FILENAME_CHARS,
        description="Optional title; omission uses a content-free placeholder.",
    )
    tier: WireTierCeiling = Field(description="Tier inherited from the source entry.")

    @field_validator("content")
    @classmethod
    def _reject_blank_content(cls, value: str) -> str:
        """Return non-blank content and refuse an empty durable document."""
        if not value.strip():
            raise ValueError("content must not be blank")
        return value

    @field_validator("title")
    @classmethod
    def _reject_blank_title(cls, value: str | None) -> str | None:
        """Return a meaningful optional title; blank is not an alternate null."""
        if value is not None and not value.strip():
            raise ValueError("title must not be blank")
        return value


class VoiceDraftUpsertResponse(_WireModel):
    """The result of creating or updating one durable Voice Draft."""

    status: Literal["ok"] = Field(description="Always ok; failure is an error.")
    tier_ceiling: WireTierCeiling = Field(description="Ceiling the call ran at.")
    external_id: str = Field(description="Consumer-owned durable identity.")
    fragment_id: str = Field(description="Stable vault-side fragment identity.")
    action: JournalAction = Field(description="Created, updated, or unchanged.")
    tier: WireTierCeiling = Field(description="Tier inherited from the source entry.")
    attribution: VoiceDraftAttribution = Field(
        description="Fixed AI attribution and zero voice weight.",
    )


class VoiceDraftReadResponse(_WireModel):
    """One persisted Voice Draft recalled by its external id."""

    status: Literal["ok"] = Field(description="Always ok; failure is an error.")
    tier_ceiling: WireTierCeiling = Field(description="Ceiling the call ran at.")
    external_id: str = Field(description="Consumer-owned durable identity.")
    fragment_id: str = Field(description="Stable vault-side fragment identity.")
    title: str = Field(description="Stored draft title.")
    content: str = Field(description="Stored AI-authored markdown.")
    tier: WireTierCeiling = Field(description="Persisted privacy tier.")
    attribution: VoiceDraftAttribution = Field(
        description="Fixed AI attribution and zero voice weight.",
    )


class VoiceDraftDeleteResponse(_WireModel):
    """Confirmation that one addressed Voice Draft is absent from the vault.

    Its note, index row, cached vectors and ledger rows have been removed and
    read back as gone. From contract 0.62 (#1854) the same body answers a delete
    of a draft that was already absent.
    """

    status: Literal["ok"] = Field(description="Always ok; failure is an error.")
    tier_ceiling: WireTierCeiling = Field(description="Ceiling the call ran at.")
    external_id: str = Field(description="Consumer-owned identity that was retracted.")
    action: Literal["deleted"] = Field(
        description="Always deleted: the draft is absent, now or already."
    )


class LetterNote(_WireModel):
    """The margin note a letter expands, as the caller stored it.

    Attributes:
        kind: The note's kind, as a short lowercase token. Deliberately not
            :class:`NoteKind`: the caller's own note vocabulary may differ from
            the reflect tool's, and the field is a label for the prompt, not a
            classification Creek relies on. The pattern keeps it a token and
            never a second channel of prose.
        anchor_text: The passage of the entry the note is anchored to.
        note: The margin note itself.
    """

    kind: str = Field(
        pattern=LETTER_NOTE_KIND_PATTERN,
        description="Short lowercase token naming the note's kind.",
    )
    anchor_text: str = Field(description="The passage the note anchors to.")
    note: str = Field(
        max_length=MAX_LETTER_NOTE_CHARS,
        description="The margin note the letter expands.",
    )

    @field_validator("anchor_text", "note")
    @classmethod
    def _reject_blank(cls, value: str) -> str:
        """Refuse a whitespace-only anchor or note.

        Args:
            value: The submitted text.

        Returns:
            *value* unchanged when it carries a non-space character.

        Raises:
            ValueError: When *value* is empty or whitespace-only.
        """
        if not value.strip():
            raise ValueError("anchor_text and note must not be blank")
        return value


class CourseFrequency(StrEnum):
    """Which frequency a piece of the caller's course is about."""

    F1 = "F1"
    F2 = "F2"
    F3 = "F3"
    F4 = "F4"
    F5 = "F5"
    F6 = "F6"
    F7 = "F7"
    F8 = "F8"
    F9 = "F9"
    F10 = "F10"


class CoursePhase(StrEnum):
    """Which phase of the wavelength a piece of the caller's course is about."""

    RISING = "rising"
    PEAKING = "peaking"
    WITHDRAWAL = "withdrawal"
    DIMINISHING = "diminishing"
    BOTTOMING_OUT = "bottoming_out"
    RESTORATION = "restoration"


class LetterCourseNote(_WireModel):
    """One piece of the caller's course, and the place on the map it is about.

    Attributes:
        frequency: The frequency it is about.
        phase: The phase it is about; absent when it is about every phase.
        title: What it is called.
        text: What it teaches.
    """

    frequency: CourseFrequency = Field(description="The frequency it is about.")
    phase: CoursePhase | None = Field(
        default=None, description="The phase it is about; absent for every phase."
    )
    title: str = Field(
        min_length=1,
        max_length=MAX_FILENAME_CHARS,
        description="What the piece is called.",
    )
    text: str = Field(
        min_length=1,
        max_length=MAX_COURSE_NOTE_CHARS,
        description="What the piece teaches.",
    )


class LetterRequest(_WireModel):
    """Expand one margin note into its letter, stored under the path's id.

    The caller's own text: no vault tier applies to it, so the declared
    ``tier`` is both the write tier of the stored Voice Draft and the content
    tier routing reconciles with the ceiling.

    Attributes:
        content: The full journal entry the note belongs to.
        note: The margin note being expanded.
        tier: The source entry's tier. ``intimate`` is unrepresentable on the
            remote wire, so an intimate entry cannot ask for a letter at all.
        title: Optional operator-safe title; omission uses the Voice Draft
            store's content-free placeholder.
        course: The caller's course, one piece for each place on its map. The
            vault uses only the pieces about the place the entry stands and
            stores none.
        journal_external_id: The id the caller wrote this entry under with
            ``PUT /v1/journal-entries/{external_id}``, as on
            :class:`ReflectionRequest`.
        care: Whether the caller's own screen flagged the entry. The letter is
            then a careful one, read beside nothing: no place, no course, no
            past note. The vault's care guard runs either way.

    The last three are served from :data:`LETTER_BESIDE_SINCE_MINOR`.
    """

    content: str = Field(description="The full entry; must not be blank.")
    note: LetterNote = Field(description="The margin note to expand.")
    tier: WireTierCeiling = Field(description="Tier inherited from the source entry.")
    title: str | None = Field(
        default=None,
        max_length=MAX_FILENAME_CHARS,
        description="Optional title; omission uses a content-free placeholder.",
    )
    course: list[LetterCourseNote] | None = Field(
        default=None,
        min_length=1,
        max_length=MAX_COURSE_NOTES,
        description="The caller's course, by place on its map (0.67+).",
    )
    journal_external_id: str | None = Field(
        default=None,
        description="The caller's own id for the entry in content (0.67+).",
    )
    care: bool | None = Field(
        default=None,
        description="Whether the caller's own screen flagged the entry (0.67+).",
    )

    @field_validator("journal_external_id")
    @classmethod
    def _require_an_addressable_id(cls, value: str | None) -> str | None:
        """Refuse an id no journal write could have been made under."""
        if value is not None and not addressable_journal_id(value):
            raise ValueError("journal_external_id must be an addressable journal id")
        return value

    @field_validator("content")
    @classmethod
    def _reject_blank_content(cls, value: str) -> str:
        """Return non-blank content and refuse an empty source entry."""
        if not value.strip():
            raise ValueError("content must not be blank")
        return value

    @field_validator("title")
    @classmethod
    def _reject_blank_title(cls, value: str | None) -> str | None:
        """Return a meaningful optional title; blank is not an alternate null."""
        if value is not None and not value.strip():
            raise ValueError("title must not be blank")
        return value


class ReplyVoice(StrEnum):
    """Which voice a letter or reflection was written in (#2126).

    The wire twin of :class:`creek.author.reply_voice.ReplyVoice`, which this
    framework-free module does not import; a test pins the two vocabularies
    equal.

    Attributes:
        OWNER: The prompt carried the owner's own style, drawn only from the
            owner's own writing: owner-authored style skills, register samples
            admitted at the caller's ceiling, or the voice fingerprint.
        HIGHER_SELF: No owner style was found; the generic Higher Self voice.
    """

    OWNER = "owner"
    HIGHER_SELF = "higher_self"


_VOICE_DESCRIPTION: Final[str] = (
    "owner when the owner's own style shaped the text, else higher_self. "
    "Since contract 0.35."
)


class RelatedPraxis(_WireModel):
    """One praxis page the reflected entry contributed to (contract 0.9, #873).

    **Compiled, not raw.** A praxis page is distilled *from* fragments, so it
    is published only when every id in its ``derived_from`` resolves to a
    fragment within the caller's ceiling — and withheld outright when its
    provenance cannot be enumerated in full. That rule lives in
    :mod:`creek_mcp.compiled_pages`; nothing on this model re-derives it, and
    no field here carries a tier, because a page that reached the wire is one
    whose whole provenance was already admitted.

    Attributes:
        title: The praxis page's title.
        praxis_type: Which of the five :class:`PraxisKind` values it is.
        status: Where it sits in the :class:`PraxisLifecycle`.
        excerpt: The page's own opening prose, whitespace-collapsed and capped
            at :data:`creek_mcp.compiled_pages.EXCERPT_CHARS`. Not a model
            summary and not grounding-checked — it is the page as written.
    """

    title: str = Field(description="The praxis page's title.")
    praxis_type: PraxisKind = Field(description="Which kind of praxis this is.")
    status: PraxisLifecycle = Field(description="Where it sits in its lifecycle.")
    excerpt: str = Field(description="The page's own opening prose, capped.")


class RelatedEddy(_WireModel):
    """One eddy the reflected entry belongs to (contract 0.9, #873).

    Carries the same compiled-page caveat as :class:`RelatedPraxis`, and one
    more that is specific to it: ``description`` and ``fragment_count`` are
    *synthesised from the eddy's members*, so publishing the page to a caller
    admitted to only some of them would hand over a summary of content they
    cannot read. :mod:`creek_mcp.compiled_pages` therefore admits an eddy only
    when the members it can enumerate account for ``fragment_count`` exactly
    **and** every one of them is within the ceiling.

    Attributes:
        title: The eddy page's title.
        description: The eddy's own one-line description; ``""`` when the page
            declares none.
        fragment_count: How many fragments the eddy clusters. A tally, so never
            negative.
        formed: The ``YYYY-MM-DD`` the eddy was first detected.
    """

    title: str = Field(description="The eddy page's title.")
    description: str = Field(description="The eddy's own description; may be empty.")
    fragment_count: int = Field(
        ge=_MIN_COUNT, description="How many fragments the eddy clusters."
    )
    formed: str = Field(description="ISO date the eddy was first detected.")


class RelatedThread(_WireModel):
    """One narrative thread the entry belongs to (contract 0.36, #2127).

    A thread page is compiled from the fragments that link to it, exactly as
    an eddy is, so it carries :class:`RelatedEddy`'s caveat:
    :mod:`creek_mcp.compiled_pages` names a thread only when one of the
    entry's seed fragments is a member, the members it can enumerate account
    for the page's ``fragment_count``, and every one of them is within the
    caller's ceiling. Only these three labels cross the wire — never the
    page's body, description or member count.

    Attributes:
        id: The thread page's own ``id``.
        title: The thread page's title.
        status: :class:`ThreadLifecycle`, from the subfolder it lives in.
    """

    id: str = Field(description="The thread page's own id.")
    title: str = Field(description="The thread page's title.")
    status: ThreadLifecycle = Field(description="active, dormant or resolved.")


_RELATED_THREADS_DESCRIPTION: Final[str] = (
    "Threads the entry belongs to; absent when none. Since contract 0.36."
)


class LetterPastNote(_WireModel):
    """One of the owner's past notes a letter was shown (#2531).

    Attributes:
        fragment_id: The note's stable vault-side identity.
        external_id: The caller's own id for it, when the caller wrote it with
            ``PUT /v1/journal-entries/{external_id}``; else ``null``.
    """

    fragment_id: str = Field(description="Stable vault-side fragment identity.")
    external_id: str | None = Field(
        description="The caller's own journal id for the note, or null."
    )


class LetterResponse(_WireModel):
    """The letter the vault wrote, and the Voice Draft now holding it.

    Attributes:
        status: Always ``"ok"``. Failure is an :class:`ErrorEnvelope`, and an
            acute-distress entry is a :class:`CareEscalationResponse`.
        tier_ceiling: The caller's declared ceiling, echoed.
        external_id: The caller-owned id; ``DELETE
            /v1/voice-drafts/{external_id}`` retracts the letter.
        fragment_id: The stable vault-side fragment identity.
        action: ``created`` for a new letter, ``unchanged`` when the id already
            held one, which is returned as stored without a model call.
        tier: The stored letter's tier.
        title: The stored title.
        letter: The letter text. Free model prose, never a verbatim quote. A
            new letter is capped at :data:`MAX_LETTER_CHARS`; an ``unchanged``
            one is returned exactly as stored, so a draft put by
            ``PUT /v1/voice-drafts`` is never truncated on the way out.
        attribution: Fixed AI attribution and zero voice weight.
        inference_source: The route that answered, one of ``pool:creek``,
            ``pool:attested:<vendor>``, ``request_key:<vendor>`` or ``local``
            (ADR-0016 Decision 1 item 11). Since contract 0.19, and omitted
            for a caller declaring an earlier minor. Also omitted — rather
            than guessed — on an answer this vocabulary does not label, which
            today is an operator's own cloud key on a self-hosted vault or an
            attested enclave (unreadable, and still off-device). The
            consumer's use for the field is to notice a route it did not
            expect, so a label the server cannot stand behind would be worse
            than none.
        voice: Which voice the letter was written in (#2126): ``owner`` when
            the owner's own style shaped it, ``higher_self`` otherwise. An
            ``unchanged`` letter reports the voice it was stored with, and a
            letter stored before contract 0.35 is ``higher_self``. Since
            contract 0.35, and omitted for a caller declaring an earlier minor.
        related_praxis: At most three :class:`RelatedPraxis` the letter's
            source entry touches (#2127), selected and admitted exactly as on
            :class:`ReflectionResponse`.
        related_eddies: At most two :class:`RelatedEddy`, the same way.
        related_threads: At most two :class:`RelatedThread`, the same way.
            Each of the three is absent when nothing qualifies, and for a
            caller declaring a minor below
            :data:`RELATED_SURFACES_SINCE_MINOR`.
        past_notes: Every past note the letter was shown, whether or not it
            speaks of it, so the caller can remove the letter when one of its
            own pages goes. Absent when there are none, and for a caller
            declaring a minor below :data:`LETTER_BESIDE_SINCE_MINOR`.
    """

    status: Literal["ok"] = Field(description="Always ok; failure is an error.")
    tier_ceiling: WireTierCeiling = Field(description="Ceiling the call ran at.")
    external_id: str = Field(description="Consumer-owned durable identity.")
    fragment_id: str = Field(description="Stable vault-side fragment identity.")
    action: Literal[JournalAction.CREATED, JournalAction.UNCHANGED] = Field(
        description="Created, or unchanged when the id already held a letter.",
    )
    tier: WireTierCeiling = Field(description="Tier of the stored letter.")
    title: str = Field(description="Stored letter title.")
    letter: str = Field(description="The letter text; free model prose.")
    attribution: VoiceDraftAttribution = Field(
        description="Fixed AI attribution and zero voice weight.",
    )
    inference_source: str | None = Field(
        default=None,
        pattern=INFERENCE_SOURCE_PATTERN,
        description=(
            "Route that answered: pool:creek, pool:attested:<vendor>, "
            "request_key:<vendor> or local. Since contract 0.19."
        ),
    )
    voice: ReplyVoice | None = Field(default=None, description=_VOICE_DESCRIPTION)
    related_praxis: list[RelatedPraxis] | None = Field(
        default=None,
        max_length=_MAX_RELATED_PRAXIS,
        description="Praxis the source entry touches; absent when none. Since 0.36.",
    )
    related_eddies: list[RelatedEddy] | None = Field(
        default=None,
        max_length=_MAX_RELATED_EDDIES,
        description="Eddies the source entry belongs to; absent when none. Since 0.36.",
    )
    related_threads: list[RelatedThread] | None = Field(
        default=None,
        max_length=_MAX_RELATED_THREADS,
        description=_RELATED_THREADS_DESCRIPTION,
    )
    past_notes: list[LetterPastNote] | None = Field(
        default=None,
        max_length=_MAX_LETTER_PAST_NOTES,
        description="Past notes the letter was shown; absent when none. Since 0.67.",
    )


class UploadIfExists(StrEnum):
    """What an upload does when its ``external_id`` holds a different document.

    Contract 0.57 (#2308). Mirrors
    :data:`creek_mcp.tools.upload.IF_EXISTS_CHOICES`, which a test pins it to.

    Attributes:
        REPLACE: Update the held document in place; the default, and every
            upload's behaviour before 0.57.
        REFUSE: Refuse with ``409 document_exists`` and write nothing, so the
            consumer can ask its writer before one file replaces another.
            ``created`` and ``unchanged`` are answered as under ``replace``.
    """

    REPLACE = "replace"
    REFUSE = "refuse"


class UploadRequest(_WireModel):
    """One document's bytes, handed to the vault under a stable id (#1524).

    The wire half of :func:`creek_mcp.tools.upload.upload_tool`, and
    deliberately its *subset*: it carries no ``source_type``. The tool refuses
    that override because the ``chatgpt`` / ``claude`` / ``discord`` /
    ``substack`` ingestors are directory-only and would discover nothing from a
    single staged file, reporting a silent no-op as a success. Dispatch is by
    the filename's extension, through
    :func:`creek.ingest.route_to_ingestor`, and nothing else. Uploading a whole
    export archive is tracked separately, in #1525.

    **JSON and base64, never multipart.** The consumer's HTTP client is JSON
    and its CI bans ``python-multipart``, so a multipart route would be one
    neither end could use. The cost is the ~33% base64 expansion, which is what
    :data:`creek_mcp.api.routes.UPLOAD_MAX_BODY_BYTES` is sized around.

    Attributes:
        filename: The caller's original filename. Only its **extension** is
            trusted, and only to choose an ingestor; the staged file's name is
            derived from *external_id*, so nothing here reaches a path.
        content_base64: The document's bytes, base64-encoded. Refused when
            blank; refused by the tool when it is not valid base64, and — via
            the encoded-length guard — before an oversize payload is ever
            turned into memory.
        external_id: The consumer-side stable id, and the idempotency key. The
            same id updates in place (unless *if_exists* is ``refuse``); a new
            id creates a new fragment.
        timestamp: Optional ISO-8601 upload time, accepted for symmetry with
            :class:`JournalUpsertRequest` and echoed nowhere on disk — a binary
            document has no frontmatter to put it in, so the fragment's
            timestamp comes from the ingestor.
        tier: The tier to file the document at. **Required, and typed
            :class:`WireTierCeiling`,** so ``intimate`` is not expressible and
            omission is not defaultable. Both halves matter: #1494 removed this
            field's ``open`` default from ``creek.upload`` precisely because
            only the caller knows what the document holds, and a default filed
            intimate-derived bytes in the clear.
        if_exists: What to do when *external_id* already holds a different
            document (#2308): ``replace`` (absent means ``replace``) updates
            it in place; ``refuse`` answers ``409 document_exists`` and
            writes nothing. Re-sending identical bytes is never a conflict.
            Honoured on a single document only: an export archive, a loose
            export ``.json`` and a Substack manifest never replace anything,
            so there it is accepted and changes nothing. Served from
            :data:`UPLOAD_IF_EXISTS_SINCE_MINOR`.
    """

    filename: str = Field(
        max_length=MAX_FILENAME_CHARS,
        description="Original filename; only its extension is trusted.",
    )
    content_base64: str = Field(description="The document's bytes, base64.")
    external_id: str = Field(
        max_length=MAX_EXTERNAL_ID_CHARS,
        description="Consumer-side stable id; the idempotency key.",
    )
    timestamp: str | None = Field(
        default=None,
        description="Optional client-supplied upload time.",
    )
    tier: WireTierCeiling = Field(description="Tier to file the document at.")
    if_exists: UploadIfExists | None = Field(
        default=None,
        description=(
            "replace (absent means replace) updates a different document held "
            "under external_id; refuse answers 409 document_exists and writes "
            "nothing. Single documents only; an archive, loose export or "
            "manifest never replaces. Since 0.57."
        ),
    )

    @field_validator("filename", "content_base64", "external_id")
    @classmethod
    def _reject_blank(cls, value: str) -> str:
        """Refuse a whitespace-only value on any of the three required strings.

        One validator over three fields rather than three validators: they
        share a rule, and a rule stated three times is one that gets relaxed
        twice.

        Args:
            value: The submitted field value.

        Returns:
            *value* unchanged when it carries a non-space character.

        Raises:
            ValueError: When *value* is empty or whitespace-only.
        """
        if not value.strip():
            raise ValueError("must not be blank")
        return value


class UploadResponse(_WireModel):
    """The result of an idempotent document upload.

    **There is deliberately no ``tier`` field**, and its absence is the whole
    of this model's privacy argument. ``creek classify`` is escalate-only and
    :meth:`creek.vault.writer.VaultWriter.update_fragment` re-derives a
    fragment's tier the same way, so an uploaded ``.md`` whose own frontmatter
    declares ``intimate`` is filed at ``intimate`` however modest a tier the
    caller declared. A ``tier`` field here would have exactly two possible
    values and both are wrong: echo the declared tier and the response asserts
    something about the file on disk that is false — the #1491 defect, where a
    response claimed a tier the bytes did not carry — or report the resolved
    tier and the response becomes a tier oracle, spelled in a vocabulary
    (:class:`WireTierCeiling`) that cannot even express the answer. So the
    response says only what it can say truthfully: which ceiling the call ran
    at, and which fragments now exist.

    Attributes:
        status: Always ``"ok"``. Failure is an :class:`ErrorEnvelope`.
        tier_ceiling: The ceiling the call was served under — the caller's own
            declared value, echoed for correlation and carrying no bit of the
            vault's state.
        external_id: The consumer-side identity of the document, unchanged.
        fragment_id: The vault-side identity now backing it. For the
            one-fragment-per-file majority this is simply *the* fragment; for a
            document that splits (a multi-sheet workbook) it is the first of
            :attr:`affected_fragment_ids` in ledger-key order, which is
            deterministic across runs.
        affected_fragment_ids: **Every** fragment this document produced, in
            that same order. Published rather than left implicit because a
            right-to-be-forgotten request answered from ``fragment_id`` alone
            would miss the other sheets of a workbook (#1305).
        action: Whether the upload created, updated, or changed nothing.
        source_type: The ingestor the extension dispatched to (``markdown``,
            ``document``, ``spreadsheet``, …). Derived from the caller's own
            filename, so it discloses nothing, and worth publishing because
            "which reader interpreted my bytes" is otherwise unknowable.
        warnings: Content-free operator advisories this ingest produced, absent
            entirely when there were none — the same optional-and-omitted shape
            :class:`JournalUpsertResponse` uses, and for the same reason. This
            is the surface that most needs it: the collapsed-unit advisory
            reports actual data loss on the multi-sheet workbook path. Every
            entry is proven ceiling-safe at the producer (see
            :attr:`creek.ingest.pipeline.IngestRunResult.ceiling_safe_warnings`).
    """

    status: Literal["ok"] = Field(description="Always ok; failure is an error.")
    tier_ceiling: WireTierCeiling = Field(description="Ceiling the call ran at.")
    external_id: str = Field(description="Consumer-side document identity.")
    fragment_id: str = Field(description="Vault-side fragment identity.")
    affected_fragment_ids: list[str] = Field(
        description="Every fragment this document produced, in ledger order.",
    )
    action: JournalAction = Field(description="Created, updated, or unchanged.")
    source_type: str = Field(description="Ingestor the extension dispatched to.")
    warnings: list[str] | None = Field(
        default=None,
        description=(
            "Content-free operator advisories this upload produced; absent when none."
        ),
    )


class DriveConnectionState(StrEnum):
    """The four states the read-only Drive connector can be in (#1527).

    A closed enum rather than a boolean, because the three unusable states are
    answered by three different operator actions and a client that could only
    see ``connected: false`` would have to guess which to prompt for.

    **Every member is a fact about this server's own configuration**, never
    about the user's Drive: no file, folder, id or count is expressible here.

    Attributes:
        CONNECTED: A cached credential exists and is usable, so a sync will
            run without a human present.
        NOT_CONNECTED: No cached credential. The operator authorises with
            ``creek gdrive --download`` on the host; there is no ``/v1`` route
            that can do it for them.
        EXPIRED: A credential exists but has lapsed and carries no refresh
            token, so it cannot be renewed non-interactively. The same
            operator action clears it.
        UNSUPPORTED: The optional Google client libraries are not installed on
            this server, so no credential could be used even if one existed.
            Distinguished from :attr:`NOT_CONNECTED` because the remedy is an
            install rather than an authorisation, and a client that conflated
            them would send the operator round a loop that cannot terminate.
    """

    CONNECTED = "connected"
    NOT_CONNECTED = "not_connected"
    EXPIRED = "expired"
    UNSUPPORTED = "unsupported"


class DriveConnectorStatusResponse(_WireModel):
    """What ``GET /v1/connectors/drive`` reports about the connector (#1527).

    **The one thing this model must never carry is the credential**, and its
    closed field list is what enforces that: ``_WireModel`` forbids extras, so
    a token cannot be bolted on without editing this class and the schema it
    publishes. What a caller gets is the *state* of the connection and the
    *scope set* it was granted under — never the token, the refresh token, the
    client secret, or the path any of them live at.

    Publishing connection state deliberately is not in tension with the
    no-oracle rule the refusals follow. This route **is** the negotiated
    disclosure — a client that cannot tell "connected" from "not connected"
    cannot render a connect button — and it is reachable only by an
    authenticated consumer. The rule the refusals keep is the complementary
    one: because this route answers the question honestly, no *other* route
    has any reason to leak the answer sideways.

    Attributes:
        status: Always ``"ok"``. An unreadable vault or config is an
            :class:`ErrorEnvelope`, not a state.
        tier_ceiling: The ceiling the call ran at — the caller's own declared
            value, echoed for correlation.
        connection: The connector's state.
        scopes: The OAuth scope set the cached credential was requested
            under, verbatim. Published because a client showing a user "Creek
            can read your Drive" should be able to *check* that claim rather
            than repeat it;
            :meth:`creek.config.GoogleDriveConfig.validate_readonly_scopes`
            refuses to construct a config carrying anything else, so a widened
            scope cannot reach this field without failing validation first.
        can_sync: Whether ``POST /v1/connectors/drive/syncs`` would run rather
            than refuse. Derived from :attr:`connection` and published
            separately so a client need not encode this server's state
            algebra to know whether its button is live.
    """

    status: Literal["ok"] = Field(description="Always ok; failure is an error.")
    tier_ceiling: WireTierCeiling = Field(description="Ceiling the call ran at.")
    connection: DriveConnectionState = Field(description="Connector state.")
    scopes: list[str] = Field(
        description="Read-only OAuth scopes the credential was granted under.",
    )
    can_sync: bool = Field(description="True when a sync would run, not refuse.")


class DriveSyncResponse(_WireModel):
    """The tally of one incremental Drive sync (#1527).

    **Counts, and nothing but counts.** Not a file name, not a folder name,
    not a Drive id, not a fragment id, not a tier. Every one of those is the
    user's own content or a handle onto it, and this response is the only
    thing a remote caller learns from a run that may have touched material far
    above its ceiling — a sync ingests whatever the user's own Drive holds,
    because the tier of that content is derived from the content, never
    declared by the caller.

    That is also why there is no ``affected_fragment_ids`` here, despite
    :class:`UploadResponse` publishing one for the #1305 right-to-be-forgotten
    argument. An upload's fragments are the caller's own bytes, handed over a
    moment earlier; a sync's are the vault owner's, and a list of them handed
    to an ``open``-ceiling consumer is a corpus enumeration primitive dressed
    as a receipt. The vault-side record of what a sync wrote is the ingest
    ledger, which RTBF already reads.

    Attributes:
        status: Always ``"ok"``. Failure is an :class:`ErrorEnvelope`.
        tier_ceiling: The ceiling the call ran at.
        files_fetched: Files Drive reported as newer than the local copy and
            this run downloaded.
        files_unchanged: Files the incremental skip passed over. This is the
            number that makes a second sync of an untouched Drive visibly a
            no-op rather than an invisible one.
        files_failed: Files whose download raised. The run continues past
            each, so a quota blip mid-sync does not abandon the rest — and the
            count is published because a caller told only about successes
            would believe an incomplete sync was complete. The *reasons* stay
            in the server log: they interpolate Drive file names.
        fragments_failed: Files that downloaded cleanly and then failed to
            become fragments — a per-unit assemble or write error. Published
            separately from ``files_failed`` because the two are different
            shortfalls: one never landed, the other landed and was lost.
            Without it a sync whose content half-failed reports ``ok`` with
            silently fewer fragments and no signal anywhere.
        files_unsupported: Files that downloaded cleanly and were **not**
            ingested, because their extension names a format Creek must not
            read as one document (#1526) — a conversation export, an archive,
            a legacy binary Office file. Published rather than folded into
            :attr:`files_failed`, which would be untrue, and rather than left
            out, which would be worse: a fetched-but-undigested file is
            precisely the silent no-op this whole surface exists to prevent.
            The bytes are in the staging mirror and ``creek ingest`` can read
            them; nothing is lost, but nothing happened either.
        fragments_created: Fragments this run's ingest newly wrote.
        fragments_updated: Fragments it rewrote in place.
        fragments_unchanged: Fragments the ledger recognised as identical.
    """

    status: Literal["ok"] = Field(description="Always ok; failure is an error.")
    tier_ceiling: WireTierCeiling = Field(description="Ceiling the call ran at.")
    files_fetched: int = Field(ge=0, description="Files downloaded this run.")
    files_unchanged: int = Field(ge=0, description="Files the skip passed over.")
    files_failed: int = Field(ge=0, description="Files whose download raised.")
    files_unsupported: int = Field(
        ge=0,
        description="Files fetched but of a format Creek must not ingest.",
    )
    fragments_failed: int = Field(
        ge=0,
        description=(
            "Files that downloaded cleanly and then failed to become "
            "fragments. Distinct from files_failed, which is a download that "
            "never landed."
        ),
    )
    fragments_created: int = Field(ge=0, description="Fragments newly written.")
    fragments_updated: int = Field(ge=0, description="Fragments rewritten.")
    fragments_unchanged: int = Field(ge=0, description="Fragments left as they were.")


class DriveDisconnectResponse(_WireModel):
    """The outcome of ``DELETE /v1/connectors/drive`` (#1527).

    Idempotent, and constant-shaped: disconnecting an already-disconnected
    connector is a success, and reports the same
    :attr:`~DriveConnectionState.NOT_CONNECTED` as disconnecting a live one.
    That is why :attr:`connection` is published rather than a
    ``token_erased`` boolean — the latter would answer "was there a
    credential a moment ago", which is a question about the past that this
    verb has no reason to answer.

    Attributes:
        status: Always ``"ok"``.
        tier_ceiling: The ceiling the call ran at.
        connection: The state afterwards. Always
            :attr:`~DriveConnectionState.NOT_CONNECTED` on a ``200``: the
            local credential is erased before the response is built, and a
            failure to erase it is an :class:`ErrorEnvelope` rather than a
            success reporting that nothing happened.
        remote_revoked: Whether Google's revocation endpoint confirmed the
            credential is dead on their side too. ``False`` does **not** mean
            the local erase failed — it means the operator should finish the
            job at Google's account page, which is the one piece of advice a
            client can act on and cannot derive.
    """

    status: Literal["ok"] = Field(description="Always ok; failure is an error.")
    tier_ceiling: WireTierCeiling = Field(description="Ceiling the call ran at.")
    connection: DriveConnectionState = Field(description="State after the call.")
    remote_revoked: bool = Field(description="Google confirmed the revocation.")


class DriveAuthorizationRequest(_WireModel):
    """Begin a Drive authorization for a redirect URI the *caller* owns (#1568).

    The one field is the whole of ADR-0012's option C. Creek mints the
    authorization URL and holds the client secret; the caller owns the public
    address Google redirects the user's browser to, and relays the resulting
    code back over the bearer credential it already holds. That is why there is
    no callback route on this server, and therefore no anonymous path through
    :class:`~creek_mcp.httpapi.auth.BearerAuthMiddleware`.

    Attributes:
        redirect_uri: The caller's own redirect URI. Absolute, ``https``, and
            fragment-free — validated here rather than left to Google, because
            a plain-``http`` redirect would carry the authorization code in the
            clear and RFC 6749 §3.1.2 forbids the fragment outright. Never a
            URI on this server.
    """

    redirect_uri: str = Field(
        min_length=1,
        max_length=_MAX_REDIRECT_URI_CHARS,
        description="Caller-owned absolute https redirect URI, no fragment.",
    )

    @field_validator("redirect_uri")
    @classmethod
    def _validate_redirect_uri(cls, value: str) -> str:
        """Reject any redirect URI the grant cannot be issued for.

        Args:
            value: The submitted URI.

        Returns:
            The URI, unchanged.

        Raises:
            ValueError: When the URI is relative, not ``https``, or carries a
                fragment. The message names the requirement and never echoes
                the value, which is caller-supplied text — a validation error
                is rendered into a ``422`` a remote caller reads.
        """
        parsed = urlparse(value)
        if parsed.scheme != _REDIRECT_URI_SCHEME:
            msg = "redirect_uri must be an absolute https URI"
            raise ValueError(msg)
        if not parsed.netloc:
            msg = "redirect_uri must name a host"
            raise ValueError(msg)
        if parsed.fragment:
            msg = "redirect_uri must not carry a fragment"
            raise ValueError(msg)
        return value


class DriveAuthorizationResponse(_WireModel):
    """The URL to send a user to, and the state binding the code (#1568).

    **Carries no secret.** The client secret stays on this host; the
    authorization URL is a public value by construction — it is what a browser
    address bar shows — and ``state`` is a server-minted nonce that is useless
    without an authorization code.

    Attributes:
        status: Always ``"ok"``. A refusal is an :class:`ErrorEnvelope`.
        tier_ceiling: The ceiling the call ran at, echoed for correlation.
        authorization_url: Where the caller sends its user. Built by
            ``google_auth_oauthlib`` from this deployment's client description
            and the config's read-only scope list, re-validated by
            :func:`creek_mcp.tools.drive_grant._readonly_scopes` on the way out
            so a remote connect button cannot widen the grant.
        state: The single-use, expiring value the eventual code must be
            presented under. It binds a relayed code to an authorization *this*
            server issued; it is not a CSRF token, because Creek never sees the
            browser.
    """

    status: Literal["ok"] = Field(description="Always ok; failure is an error.")
    tier_ceiling: WireTierCeiling = Field(description="Ceiling the call ran at.")
    authorization_url: str = Field(description="Where to send the user's browser.")
    state: str = Field(description="Single-use value the code must be relayed under.")


class DriveAuthorizationExchangeRequest(_WireModel):
    """The authorization code, relayed back to Creek (#1568).

    **One field, and the absence of the second is deliberate.** The
    ``redirect_uri`` is *not* re-supplied here: it is read from the record the
    ``state`` was issued under. A caller able to vary it between the two legs
    could complete an authorization against an address the first leg never
    named, which is exactly what binding the code to a stored authorization
    exists to prevent.

    Attributes:
        code: Google's authorization code, as the caller's redirect handler
            received it. Single-use and short-lived at Google's end too; it is
            worthless without the client secret this server holds.
    """

    code: str = Field(
        min_length=1,
        max_length=_MAX_AUTHORIZATION_CODE_CHARS,
        description="The authorization code Google handed the caller.",
    )


class ClassificationMethod(StrEnum):
    """The classification methods ``POST /v1/classifications`` serves.

    One, since contract 0.42 (#2156): ``llm``, accepted only through the
    durable job surface added at contract 0.14 (#1605), because a pass can
    take minutes or hours. The detached worker still invokes the existing
    classify tool, including ModelRouter's intimate-never-cloud gate.

    ``rules`` — keyword classification, the synchronous path from 0.10 to
    0.41 — is gone at every minor, a breaking change taken deliberately
    (epic #2155: "I'd rather fail than pass on keywords and rules"). A
    caller whose vendored schema still names it is refused ``422
    invalid_request`` for it, a code its vocabulary already holds; no keyword
    pass is ever run in its place.

    Attributes:
        LLM: Model-backed classification, returned as a durable job handle.
    """

    LLM = "llm"


class LinkMethod(StrEnum):
    """The linker stages ``POST /v1/links`` serves.

    All three :data:`creek.surface_modes.LINK_METHODS` values are expressible.
    ``embeddings`` uses the durable job surface because it is the O(n²)
    pairwise-similarity stage. From contract 0.55 (#2192) ``eddies`` and
    ``threads`` do too, paced to a managed vault's CPU budget; a caller
    declaring an earlier minor is answered synchronously with ``200``.
    ``temporal`` was deleted at contract 0.47 (#2159): it scored
    pairs by a hand-weighted label score and wrote nothing, and a body naming
    it is refused ``422 invalid_request`` at every served minor.

    **Excluding it does not make every served member cheap, and the schema
    should not be read as promising that.** ``eddies`` and ``threads`` both
    need vectors, so both fill the embeddings parquet on a cold cache — a
    local sentence-transformer pass over every uncached fragment, which is
    minutes of work on a large vault and can outrun the request deadline.
    They are served anyway because the parquet is a *cache*: the work a
    timed-out first call performs still lands, so a retry converges instead of
    starting over. Nothing about that reaches a network provider; the model is
    local (ADR-0004). Budget for the first call on a cold vault.

    Attributes:
        EDDIES: Topic clusters, materialised under ``03-Eddies/``. Embeds on a
            cold cache; each page is named by a model (0.47). A durable job
            handle from 0.55.
        THREADS: Narrative currents, materialised under ``02-Threads/``. Embeds
            on a cold cache; joins on embedding similarity only and is refused
            ``inference_unavailable`` with no vector at all (0.47). A durable
            job handle from 0.55.
        EMBEDDINGS: Pairwise similarity links, returned as a durable job handle.
    """

    EDDIES = "eddies"
    THREADS = "threads"
    EMBEDDINGS = "embeddings"


CLASSIFICATION_SCOPE_SINCE_MINOR: Final[str] = "0.40"
"""First minor whose ``ClassificationRequest`` takes ``journal_external_ids`` (#2182).

A caller declaring an earlier minor that sends the field is refused
``invalid_request``: its vendored schema has no such key, so honouring it would
serve a request that contract never described. It is a literal for the reason
:data:`_UPLOAD_MINOR` is.
"""

MAX_SCOPED_JOURNAL_IDS: Final[int] = 100
"""The most journal entries one scoped classification pass may name (#2182).

A bound rather than an open list so one request cannot turn back into a
corpus-sized walk by naming every entry; a consumer with more sends more passes.
"""


class ClassificationRequest(_WireModel):
    """A classification pass, over the whole vault or the caller's own entries (#1570).

    The default is the whole vault. The pass is idempotent and resumable —
    :func:`creek.classify.classify_engine.run_classify` short-circuits on the
    ``classification_method`` stamp it already wrote — so "classify everything"
    converges on retry.

    From contract 0.40 (#2182) a caller may instead name its **own** journal
    entries, by the ``external_id`` it wrote them under. That is still not a
    fragment selector: the ids resolve only inside the caller's own journal
    namespace, through the journal ledger, so a caller can address nothing it
    did not write, an id that resolves to nothing is skipped silently, and the
    response stays counts only. A caller-supplied *fragment* id list would be
    an enumeration primitive on a corpus this consumer cannot read; this is
    not one.

    Attributes:
        method: Which classifier to run. Required since contract 0.42
            (#2156): its old default was ``rules``, and an empty body now
            fails the schema rather than being read as a request for the
            model, so no caller is sent to a model it did not name.
        retier: Accepted for older callers and ignored. Until 2026-12-23 it
            re-derived a recorded privacy tier; a tier is the owner's now, and no
            pass moves one.
        journal_external_ids: The caller's own journal entries to classify,
            by ``external_id``, or absent for the whole vault. At most
            :data:`MAX_SCOPED_JOURNAL_IDS`; served from
            :data:`CLASSIFICATION_SCOPE_SINCE_MINOR`. A scoped pass walks only
            the fragments those entries became and appends no vault-wide
            stage-log line, so the pipeline status never reads it as having
            covered the corpus.
    """

    method: ClassificationMethod = Field(
        description="Classifier to run: llm, accepted as a durable job.",
    )
    retier: bool = Field(
        default=False,
        description="Accepted for older callers and ignored.",
    )
    journal_external_ids: list[str] | None = Field(
        default=None,
        min_length=1,
        max_length=MAX_SCOPED_JOURNAL_IDS,
        description="Classify only these own journal entries (0.40+).",
    )

    @field_validator("journal_external_ids")
    @classmethod
    def _bounded_ids(cls, value: list[str] | None) -> list[str] | None:
        """Refuse an id no journal write could have been made under.

        Args:
            value: The submitted ids, or ``None``.

        Returns:
            *value*, unchanged.

        Raises:
            ValueError: When an id is blank, longer than
                :data:`MAX_EXTERNAL_ID_CHARS`, or not printable.
        """
        if value is not None and not all(map(addressable_journal_id, value)):
            msg = "journal_external_ids must be addressable journal ids"
            raise ValueError(msg)
        return value


REPLACEMENT_CHARACTER: Final[str] = "\ufffd"
"""U+FFFD, the marker that a path segment did not survive URL decoding.

Its presence means the client's bytes and the server's string already differ, so
the id the client would address the entry by is not the id the entry was written
under. That is an idempotency key that silently does not work, which is worse
than a refusal.
"""


def addressable_journal_id(raw: str) -> bool:
    """Whether *raw* can serve as an ``external_id`` idempotency key.

    The single rule behind
    :func:`creek_mcp.httpapi.journal.admissible_external_id` (the path segment
    of every keyed write) and ``ClassificationRequest.journal_external_ids``
    (#2182), so a scope can name exactly the ids a write could have used.

    Args:
        raw: The decoded id.

    Returns:
        ``True`` when the id is non-blank, within :data:`MAX_EXTERNAL_ID_CHARS`
        — the one bound both write surfaces share — free of
        :data:`REPLACEMENT_CHARACTER`, and made entirely of printable
        characters: a control byte would reach both the staged frontmatter and
        the audit trail.
    """
    return (
        bool(raw.strip())
        and len(raw) <= MAX_EXTERNAL_ID_CHARS
        and REPLACEMENT_CHARACTER not in raw
        and raw.isprintable()
    )


class ClassificationResponse(_WireModel):
    """What one classification pass did, in counts alone (#1570).

    **Nothing here names a fragment.** No id, no path, no title, no excerpt,
    not even an error string — the engine's per-fragment errors interpolate
    file paths, so they are collapsed into :attr:`complete`. That is what makes
    it safe for this route to run over the *whole* vault while serving a caller
    capped at ``personal``: the pass reads material above the ceiling on the
    host, and reports nothing about it beyond :attr:`split_route`.

    Attributes:
        status: Always ``"ok"``. Failure is an :class:`ErrorEnvelope`.
        tier_ceiling: The ceiling the call ran at.
        method: The classifier that ran: ``llm``, the only one since 0.42.
        total: Creek fragments visited.
        classified: Fragments whose classification the model wrote this run.
            A fragment whose model call failed is not counted, and no verdict
            is written for it (#2156); it makes :attr:`complete` false.
        preserved_manual: Fragments left alone because an operator had stamped
            them by hand.
        preserved_llm: Fragments left alone by the resume short-circuit.
        privacy_tiers_assigned: Fragments whose privacy tier this run derived.
            **Zero is the expected answer for a network-seeded corpus**, and it
            is not a failure: ``POST /v1/uploads`` requires an explicit tier
            (#1497), so an uploaded fragment already carries the caller's
            declared one and the tier pass does not own it.
        retiered: Always ``0`` since 2026-12-23, when Creek stopped replacing
            recorded tiers. Kept because the published response has it.
        praxis_marked: Fragments raised to a stronger praxis potential.
        tags_extracted: Fragments that gained a hashtag ``tags`` entry.
        complete: Whether every visited fragment was processed without error
            and every model call returned a verdict.
            ``False`` means some were skipped, and — because the pass is
            resumable — that the honest next step is to call again rather than
            to treat the corpus as done. The *reasons* stay in the server log:
            each one names the file it failed on.
        inference_source: The route that answered, one of ``pool:creek``,
            ``pool:attested:<vendor>``, ``request_key:<vendor>`` or ``local``
            (ADR-0016 Decision 1 item 11). Since contract 0.19, and omitted
            for a caller declaring an earlier minor. Also omitted — rather
            than guessed — on an answer this vocabulary does not label, which
            today is an operator's own cloud key on a self-hosted vault or an
            attested enclave (unreadable, and still off-device). The
            consumer's use for the field is to notice a route it did not
            expect, so a label the server cannot stand behind would be worse
            than none. It names the route non-intimate fragments use, which is
            not always the only one: see :attr:`split_route`.
        split_route: Whether any fragment was sent to a different route from
            the one :attr:`inference_source` names (#1921). ``True`` when the
            named route may not see intimate content (the pool, a cloud key, a
            writer's key) and this pass sent an intimate fragment to the
            vault's own model instead. The label therefore only ever
            over-states what left. ``False`` means the named route is the only
            one the pass used. Since contract 0.61, and omitted for a caller
            declaring an earlier minor and for a job recorded before it. A job
            resumed after a restart reports its last run, as its counts do.
            Like ``intimate_skipped`` on :class:`LinkResponse`, ``True`` tells
            the caller that intimate content exists, and nothing else about it.
    """

    status: Literal["ok"] = Field(description="Always ok; failure is an error.")
    tier_ceiling: WireTierCeiling = Field(description="Ceiling the call ran at.")
    method: ClassificationMethod = Field(description="The classifier that ran.")
    total: int = Field(ge=0, description="Creek fragments visited.")
    classified: int = Field(ge=0, description="Fragments rewritten this run.")
    preserved_manual: int = Field(ge=0, description="Left alone: operator stamp.")
    preserved_llm: int = Field(ge=0, description="Left alone: resume stamp.")
    privacy_tiers_assigned: int = Field(ge=0, description="Tiers derived this run.")
    retiered: int = Field(
        ge=0, description="Always 0: no pass replaces a recorded tier."
    )
    praxis_marked: int = Field(ge=0, description="Fragments raised to praxis.")
    tags_extracted: int = Field(ge=0, description="Fragments that gained tags.")
    complete: bool = Field(description="Every visited fragment processed cleanly.")
    inference_source: str | None = Field(
        default=None,
        pattern=INFERENCE_SOURCE_PATTERN,
        description=(
            "Route non-intimate fragments used: pool:creek, "
            "pool:attested:<vendor>, request_key:<vendor> or local. Since "
            "contract 0.19."
        ),
    )
    split_route: bool | None = Field(
        default=None,
        description=(
            "Whether any fragment was sent to a route other than the one "
            "inference_source names: intimate fragments use the vault's own "
            "model when that route may not see them. Since contract 0.61."
        ),
    )


class LinkRequest(_WireModel):
    """One linker stage over the whole vault (#1570).

    ``method`` is required and has no default, unlike
    :class:`ClassificationRequest`'s. The three stages are not
    interchangeable — one writes adjacency into fragment frontmatter, one
    materialises ``03-Eddies/``, one materialises ``02-Threads/`` — so a
    default would silently run a pass the caller did not choose and report it
    as the one they asked for.

    Attributes:
        method: The linker stage to run.
    """

    method: LinkMethod = Field(description="Linker stage to run.")


class LinkResponse(_WireModel):
    """What one linker stage did, in counts alone (#1570).

    Counts only, for the same reason :class:`ClassificationResponse` carries
    none: the stage runs over every fragment in the vault, including material
    far above the caller's ceiling, and a thread title or an eddy name is the
    corpus talking.

    There is no ``complete`` twin of the classification field. The linker has
    no per-fragment error accumulator to collapse — a stage either finishes or
    raises, and a raise is an :class:`ErrorEnvelope` — so a boolean here would
    be a constant ``True`` wearing the shape of a fact.
    :attr:`oversized_discarded` is the honest partial-loss signal instead.

    Attributes:
        status: Always ``"ok"``. Failure is an :class:`ErrorEnvelope`.
        tier_ceiling: The ceiling the call ran at.
        method: The stage that ran, echoed for correlation.
        fragment_count: Fragments loaded from the vault.
        link_count: The stage's own count — similarity edges, eddies
            detected, or threads detected.
        largest_cluster_fragments: Members of the biggest cluster emitted; the
            proof that no single cluster swallowed the corpus (#880).
        clusters_split: Clusters re-clustered at a tighter parameter for
            exceeding the configured ceiling.
        oversized_discarded: Fragments dropped to noise because their cluster
            stayed oversized after the split budget was spent. **This is data
            loss** — those fragments carry no link at all — and it is published
            rather than folded away because a caller who cannot see it reads a
            lossy pass as a clean one (#1372).
        intimate_skipped: Fragments an off-device embedding route (the pool,
            or the writer's relayed key) refused by tier and never sent:
            INTIMATE, or with no recognisable tier. Skipped, not failed; they
            carry no embedding link. ``0`` on the local route. Since contract
            0.46, and omitted for a caller declaring an earlier minor (#2154).
        names_pending: Eddy or thread pages written under a structural
            placeholder (source and date span) and tagged ``needs-name``,
            because no model could name them: none reachable, none allowed to
            see any member by tier, or a failed answer. Membership is written;
            only the name was refused, and a later pass with a model names
            them. ``0`` for ``embeddings``. Since contract 0.47, and omitted
            for a caller declaring an earlier minor (#2159).
    """

    status: Literal["ok"] = Field(description="Always ok; failure is an error.")
    tier_ceiling: WireTierCeiling = Field(description="Ceiling the call ran at.")
    method: LinkMethod = Field(description="The linker stage that ran.")
    fragment_count: int = Field(ge=0, description="Fragments loaded from the vault.")
    link_count: int = Field(ge=0, description="The stage's own count.")
    largest_cluster_fragments: int = Field(ge=0, description="Biggest cluster's size.")
    clusters_split: int = Field(ge=0, description="Clusters re-clustered tighter.")
    oversized_discarded: int = Field(ge=0, description="Fragments dropped to noise.")
    intimate_skipped: int | None = Field(
        default=None,
        ge=0,
        description="Fragments withheld from an off-device route by tier (0.46+).",
    )
    names_pending: int | None = Field(
        default=None,
        ge=0,
        description="Pages no model could name, left on a placeholder (0.47+).",
    )


class VoiceProfilesResponse(_WireModel):
    """What one voice pass did, in counts alone (#2153).

    The pass writes the per-register profiles under ``07-Voice/`` and copies
    each register's ranked exemplars, verbatim, under
    ``07-Voice/Register-Samples/``, deleting the copies whose fragment left
    the corpus. A copy's filename is a fragment id and its body is the
    fragment, so this body carries neither: no path, no register name, no
    sample text.

    Attributes:
        status: Always ``"ok"``. Failure is a failed job.
        tier_ceiling: The ceiling the pass ran at, which was also the corpus
            ceiling of both halves.
        profiles: Profiles written, one per register with exemplars.
        samples_written: Exemplar copies written this pass.
        samples_removed: Stale copies deleted this pass: their fragment was
            deleted, rose above the ceiling, or no longer ranks.
    """

    status: Literal["ok"] = Field(description="Always ok; failure is a failed job.")
    tier_ceiling: WireTierCeiling = Field(description="Ceiling the pass ran at.")
    profiles: int = Field(ge=0, description="Voice profiles written.")
    samples_written: int = Field(ge=0, description="Register sample copies written.")
    samples_removed: int = Field(ge=0, description="Stale sample copies deleted.")


class PraxisCadence(StrEnum):
    """The ``04-Praxis`` folder a page sits in (#2184): how often it is reviewed."""

    DAILY = "Daily"
    SEASONAL = "Seasonal"
    SITUATIONAL = "Situational"


class PraxisDerivationSource(StrEnum):
    """Who made one of a praxis page's two judgments (#2183, #2184).

    ``model`` only on the writer's exact ``derived_by: model`` stamp (and, for
    the cadence, only while the page still sits where the model's type filed
    it); ``keyword`` for every page that cannot prove it, including every page
    written before the stamp existed. Never inferred upward.
    """

    MODEL = "model"
    KEYWORD = "keyword"


class PraxisWireDerivation(_WireModel):
    """How a praxis page was derived.

    Attributes:
        potential: Who judged the source a practice.
        cadence: Who chose its folder.
    """

    potential: PraxisDerivationSource = Field(
        description="Who judged the source a practice: model or keyword."
    )
    cadence: PraxisDerivationSource = Field(
        description="Who chose the page's cadence folder: model or keyword."
    )


class PraxisSourceRef(_WireModel):
    """One admitted source fragment of a praxis page.

    Attributes:
        fragment_id: The fragment's vault id.
        title: The fragment's title.
        external_id: The caller's own journal-entry id when the fragment is a
            journal entry this caller upserted; ``null`` otherwise.
    """

    fragment_id: str = Field(description="The source fragment's vault id.")
    title: str = Field(description="The source fragment's title.")
    external_id: str | None = Field(
        default=None,
        description=(
            "The caller's own journal-entry external id when the source is an "
            "entry this caller upserted; null otherwise."
        ),
    )


class PraxisSummary(_WireModel):
    """One ceiling-admitted ``04-Praxis`` page (#2184).

    Admitted only when the page's own ``privacy_tier`` stamp and every
    fragment it was derived from are within the caller's ceiling
    (:mod:`creek_mcp.praxis_pages`). No tier, no source body and no path.

    Attributes:
        praxis_id: The page's frontmatter ``id``.
        cadence: The folder it sits in.
        praxis_type: Which kind of praxis it is.
        status: Where it sits in its lifecycle.
        title: Its title.
        excerpt: Its opening prose, whitespace-collapsed and capped.
        sources: Its admitted source fragments, in ``derived_from`` order.
        derivation: How it was derived.
    """

    praxis_id: str = Field(description="The page's frontmatter id.")
    cadence: PraxisCadence = Field(description="The cadence folder it sits in.")
    praxis_type: PraxisKind = Field(description="Which kind of praxis this is.")
    status: PraxisLifecycle = Field(description="Where it sits in its lifecycle.")
    title: str = Field(description="The page's title.")
    excerpt: str = Field(description="The page's own opening prose, capped.")
    sources: list[PraxisSourceRef] = Field(
        description="The admitted source fragments, in derived_from order."
    )
    derivation: PraxisWireDerivation = Field(description="How it was derived.")


class PraxisListResponse(_WireModel):
    """``GET /v1/praxis``: every admitted page, at most 100 (#2184).

    Attributes:
        status: Always ``"ok"``; nothing admitted is an empty list.
        tier_ceiling: The ceiling the listing was admitted at.
        pages: By cadence (Daily, Seasonal, Situational), then title.
        keyword_derived: How many listed pages have either judgment not
            provably the model's.
    """

    status: Literal["ok"] = Field(description="The listing succeeded.")
    tier_ceiling: WireTierCeiling = Field(description="Ceiling admitted at.")
    pages: list[PraxisSummary] = Field(
        max_length=PRAXIS_MAX_LISTED,
        description="Admitted pages by cadence, then title.",
    )
    keyword_derived: int = Field(
        ge=0, description="Listed pages not provably model-derived."
    )


class PraxisPageResponse(_WireModel):
    """``GET /v1/praxis/{praxis_id}``: one admitted page and its body (#2184).

    Attributes:
        status: Always ``"ok"``.
        tier_ceiling: The ceiling the read was admitted at.
        page: The page's listing fields. Nested because its own ``status`` is
            the page's lifecycle status.
        markdown: The page body without frontmatter.
    """

    status: Literal["ok"] = Field(description="The read succeeded.")
    tier_ceiling: WireTierCeiling = Field(description="Ceiling admitted at.")
    page: PraxisSummary = Field(description="The page's listing fields.")
    markdown: str = Field(description="The page body without frontmatter.")


STAND_IN_VOICE_PROFILES_SINCE_MINOR: Final[str] = "0.68"
"""First minor whose stand-in reset covers ``voice-profiles`` (#2607).

A caller declaring an earlier minor vendored a closed category list without it,
so its reset leaves the old voice profiles alone and reports the categories it
always did. It is a literal for the reason :data:`_UPLOAD_MINOR` is.
"""


class StandInResetRequest(_WireModel):
    """``POST /v1/stand-ins/reset``: preview or apply the reset (#2163).

    ``dry_run`` is required and has no default: removing what the stand-ins
    wrote cannot be undone, so the caller must say which it means.

    Attributes:
        dry_run: Count only and change nothing when ``true``.
    """

    dry_run: bool = Field(
        strict=True, description="Count only; change nothing when true."
    )


class StandInCategoryName(StrEnum):
    """The categories a stand-in reset reports on, in its fixed order (#2163).

    ``voice-profiles`` is served from
    :data:`STAND_IN_VOICE_PROFILES_SINCE_MINOR`.
    """

    CLASSIFICATIONS = "classifications"
    PRAXIS_PAGES = "praxis-pages"
    DECISIONS = "decisions"
    PARADOXES = "paradoxes"
    VOICE_LEXICON = "voice-lexicon"
    RHETORICAL_PATTERNS = "rhetorical-patterns"
    REGISTER_SAMPLES = "register-samples"
    VOICE_PROFILES = "voice-profiles"
    CLUSTER_NAMES = "cluster-names"


class StandInCategoryCount(_WireModel):
    """One category of the reset, in counts alone.

    Attributes:
        category: Which stand-in output this counts.
        cleared: Items reset or removed (or, on a dry run, that would be).
        unverified: Items whose origin cannot be shown: listed, never touched.
    """

    category: StandInCategoryName = Field(description="The category counted.")
    cleared: int = Field(ge=0, description="Items cleared, or that would be.")
    unverified: int = Field(
        ge=0, description="Items of unknown origin, left untouched."
    )


class StandInResetResponse(_WireModel):
    """What one stand-in reset did or would do (#2163). Counts only.

    No path, id, title or prose crosses: every count is over the owner's own
    vault, at every tier.

    Attributes:
        status: Always ``"ok"``.
        dry_run: Whether the vault was left untouched.
        categories: One count per category, in a fixed order.
    """

    status: Literal["ok"] = Field(description="The reset ran.")
    dry_run: bool = Field(description="Whether the vault was left untouched.")
    categories: list[StandInCategoryCount] = Field(
        description="One count per category, in a fixed order."
    )


class JobState(StrEnum):
    """The closed lifecycle vocabulary for a durable pipeline job."""

    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"


class JobFailureCode(StrEnum):
    """Why a ``failed`` pipeline job failed, when the caller can act on it (#1877).

    Closed and deliberately small: a code is published only when it changes
    what the caller should do or say. Until 0.41 that meant only a failure the
    *caller* can remedy, including by resubmitting the same request. #2152
    narrows that rule rather than reversing it: ``inference_unavailable`` is
    not remediable by the caller, but leaving it codeless made it read as an
    unknown transient fault, and a client told its user a retry would fix
    something no retry can. Every other operator-side fault stays
    ``failure_code: null``, and every fault's detail stays in the server log.
    Each member is served only to a caller declaring at least the minor it was
    published at, named below; an earlier caller is served ``null`` for the
    same failure.

    Attributes:
        REQUEST_KEY_REJECTED: The writer's request-scoped provider key
            (ADR-0015) was refused by its vendor with ``401``/``403``. The
            pass stopped at the first refusal, without retrying, and nothing
            it had not yet started was sent. Retrying with the same key will
            fail the same way; the writer must replace the key. Since
            contract 0.26.
        BUSY: Another writer held the vault content-mutation lock past its
            bounded wait (#2075). The pass takes that lock before touching any
            fragment, so a timeout taking it means nothing was written; and
            both passes are idempotent and resumable, so a resubmit converges
            either way. The condition is transient — the same one the
            synchronous routes answer ``503 temporarily_unavailable`` — so
            resubmit the same request, with backoff. Since contract 0.29.
        INFERENCE_UNAVAILABLE: No inference route could run the pass (#2152):
            the embedding model cannot load and no pool is live, or the
            ``llm`` classifier has no reachable provider. Final for this
            vault until its operator adds a model or a pool, so **do not
            resubmit**: the same request fails the same way. Content-free;
            the model name, cache path and loader error stay in the operator
            log. Since contract 0.41.
        INTERRUPTED: The pass was cut off by a process restart, a deploy or a
            Machine stop more often than the vault resumes one (#2203). A job
            cut off by a restart is re-queued when the vault next starts and
            continues where it stopped; this code means it was cut off again
            after its last allowed resume, so the vault gave it up rather than
            loop. The work it finished is kept, because both passes are
            resumable: a resubmit continues from there. Resubmit once; if it
            ends ``interrupted`` again, the pass itself is likely what stops
            the process, so tell the owner rather than retrying. Since
            contract 0.56.
        PRIVACY_REFUSED: A staged upload (#2129) was refused when it ran,
            for the reason a synchronous upload answers ``privacy_refused``:
            it would overwrite a fragment above the caller's ceiling. Nothing
            was written; do not resubmit. Since contract 0.59.
        DOCUMENT_EXISTS: A staged upload sent with ``if_exists: refuse`` met
            a different document already held under its ``external_id`` when
            it ran, as ``409 document_exists`` does synchronously. Nothing was
            written. Since contract 0.59.
        UNSUPPORTED_SOURCE: A staged upload was not a format Creek ingests as
            a document, as ``415 unsupported_source`` says synchronously.
            Nothing was written; count it skipped. Since contract 0.59.
        INVALID_REQUEST: A staged upload was refused when it ran for a reason
            in the request itself, as ``invalid_request`` says synchronously:
            its ``external_id`` is already bound to a different extension, or
            the archive it carried could not be read safely. Nothing was
            written; do not resubmit it unchanged. Since contract 0.59.
        PURGED: A staged upload's document was erased — a purge of the
            document it would have updated, or of the whole vault — before it
            ran. Its queued bytes were erased with it and nothing was
            written. The erasure is the owner's decision: **do not
            resubmit**, and drop any local copy kept for the retry. Since
            contract 0.59.
    """

    REQUEST_KEY_REJECTED = "request_key_rejected"
    BUSY = "busy"
    INFERENCE_UNAVAILABLE = "inference_unavailable"
    INTERRUPTED = "interrupted"
    PRIVACY_REFUSED = "privacy_refused"
    DOCUMENT_EXISTS = "document_exists"
    UNSUPPORTED_SOURCE = "unsupported_source"
    INVALID_REQUEST = "invalid_request"
    PURGED = "purged"


JOB_FAILURE_CODE_SINCE_MINOR_BY_CODE: Final[Mapping[JobFailureCode, str]] = (
    MappingProxyType(
        {
            JobFailureCode.REQUEST_KEY_REJECTED: JOB_FAILURE_CODE_SINCE_MINOR,
            JobFailureCode.BUSY: BUSY_FAILURE_CODE_SINCE_MINOR,
            JobFailureCode.INFERENCE_UNAVAILABLE: INFERENCE_UNAVAILABLE_SINCE_MINOR,
            JobFailureCode.INTERRUPTED: INTERRUPTED_FAILURE_CODE_SINCE_MINOR,
            JobFailureCode.PRIVACY_REFUSED: UPLOAD_STAGING_SINCE_MINOR,
            JobFailureCode.DOCUMENT_EXISTS: UPLOAD_STAGING_SINCE_MINOR,
            JobFailureCode.UNSUPPORTED_SOURCE: UPLOAD_STAGING_SINCE_MINOR,
            JobFailureCode.INVALID_REQUEST: UPLOAD_STAGING_SINCE_MINOR,
            JobFailureCode.PURGED: UPLOAD_STAGING_SINCE_MINOR,
        }
    )
)
"""The first minor each :class:`JobFailureCode` member may be served at.

Total over the enum (a test pins it), so a new member cannot ship without a
since-minor: a caller whose declared minor is below a member's entry vendored
a closed vocabulary without it and is served ``failure_code: null`` instead,
by :func:`creek_mcp.httpapi.generation.served_job_failure_code`. Read-only, because
the window it encodes is a published fact rather than runtime state.
"""


JobId: TypeAlias = UUID
"""An opaque server-generated identifier for one durable pipeline job."""


class UploadBundleMember(_WireModel):
    """One declared member of an upload bundle (#2309).

    Attributes:
        path: The member's entry name inside the bundle's ZIP, exactly as the
            archive spells it. Its basename plays a lone upload's
            ``filename``: only its extension is trusted, and only to choose
            an ingestor. The staged file's name derives from *external_id*.
        external_id: The member's stable id and idempotency key, exactly as
            on :class:`UploadRequest`: a document uploaded alone and later
            inside a bundle under the same id is one fragment.
    """

    path: str = Field(
        max_length=MAX_BUNDLE_PATH_CHARS,
        description="The member's entry name inside the ZIP.",
    )
    external_id: str = Field(
        max_length=MAX_EXTERNAL_ID_CHARS,
        description="Consumer-side stable id; the idempotency key.",
    )

    @field_validator("path", "external_id")
    @classmethod
    def _reject_blank(cls, value: str) -> str:
        """Refuse a whitespace-only path or id.

        Args:
            value: The submitted field value.

        Returns:
            *value* unchanged when it carries a non-space character.

        Raises:
            ValueError: When *value* is empty or whitespace-only.
        """
        if not value.strip():
            raise ValueError("must not be blank")
        return value


class UploadBundleRequest(_WireModel):
    """One ZIP of loose documents, each under its own declared id (#2309).

    Attributes:
        content_base64: The ZIP's bytes, base64-encoded, under the same
            decoded cap as one upload. Its file entries must be exactly the
            declared member paths.
        tier: The tier every member is filed at. Required and typed
            :class:`WireTierCeiling`, as on :class:`UploadRequest`.
        timestamp: Optional ISO-8601 upload time, echoed nowhere on disk.
        members: 1 to :data:`MAX_BUNDLE_MEMBERS` members, processed in this
            order, with no path and no ``external_id`` repeated. There is no
            ``if_exists``: a folder member's identity includes its path, and
            replacing in place is the intent.
    """

    content_base64: str = Field(description="The bundle ZIP's bytes, base64.")
    tier: WireTierCeiling = Field(description="Tier to file every member at.")
    timestamp: str | None = Field(
        default=None,
        description="Optional client-supplied upload time.",
    )
    members: list[UploadBundleMember] = Field(
        min_length=1,
        max_length=MAX_BUNDLE_MEMBERS,
        description="The ZIP's members, in processing order; paths and ids distinct.",
    )

    @field_validator("content_base64")
    @classmethod
    def _reject_blank_payload(cls, value: str) -> str:
        """Refuse a whitespace-only payload.

        Args:
            value: The submitted payload.

        Returns:
            *value* unchanged when it carries a non-space character.

        Raises:
            ValueError: When *value* is empty or whitespace-only.
        """
        if not value.strip():
            raise ValueError("must not be blank")
        return value

    @model_validator(mode="after")
    def _reject_repeats(self) -> UploadBundleRequest:
        """Refuse a member list that repeats a path or an ``external_id``.

        Returns:
            The request unchanged.

        Raises:
            ValueError: When a path or an id appears twice.
        """
        paths = [member.path for member in self.members]
        ids = [member.external_id for member in self.members]
        if len(set(paths)) != len(paths) or len(set(ids)) != len(ids):
            raise ValueError("member paths and external_ids must be distinct")
        return self


class UploadBundleOutcome(StrEnum):
    """What happened to one bundle member (#2309).

    Attributes:
        CREATED: Written as a new fragment.
        UPDATED: An existing fragment under its id was updated in place.
        UNCHANGED: The same bytes were already held; nothing was written.
        REFUSED: Refused, with the code a lone upload would have answered;
            nothing of it was written. The other members are unaffected.
        DEFERRED: The bundle's time budget was spent before this member
            started; nothing of it was written. Send it again.
    """

    CREATED = "created"
    UPDATED = "updated"
    UNCHANGED = "unchanged"
    REFUSED = "refused"
    DEFERRED = "deferred"


class UploadBundleMemberResult(_WireModel):
    """One member's outcome, in declared order. Content-free (#2309).

    Attributes:
        path: The declared path, echoed.
        external_id: The declared id, echoed.
        outcome: What happened to it.
        fragment_id: The fragment it is, when written or unchanged.
        affected_fragment_ids: Every fragment it is, when written or
            unchanged.
        code: The :class:`ErrorCode` a lone upload would have answered, when
            refused.
    """

    path: str = Field(description="The declared path.")
    external_id: str = Field(description="The declared id.")
    outcome: UploadBundleOutcome = Field(description="What happened to it.")
    fragment_id: str | None = Field(
        default=None, description="The fragment it is; absent unless ingested."
    )
    affected_fragment_ids: list[str] | None = Field(
        default=None,
        description="Every fragment it is; absent unless ingested.",
    )
    code: ErrorCode | None = Field(
        default=None, description="The lone upload's error code; only when refused."
    )


class UploadBundleResponse(_WireModel):
    """The answer to ``POST /v1/upload-bundles``: one row per member (#2309).

    Attributes:
        status: Always ``ok``; a whole-bundle refusal is an error envelope.
        tier_ceiling: The admitted ceiling, as on :class:`UploadResponse`.
        members: One row per declared member, in declared order.
    """

    status: Literal["ok"] = Field(description="Always ok.")
    tier_ceiling: WireTierCeiling = Field(description="The admitted ceiling.")
    members: list[UploadBundleMemberResult] = Field(
        description="One outcome per declared member, in declared order."
    )


class UploadManifestResponse(_WireModel):
    """A loose Substack ``posts.csv`` recognised as its export manifest (#2123).

    The ``202`` twin of :class:`UploadResponse`. adepthood's folder import
    sends an unzipped export one file at a time; the manifest among them is
    metadata, not writing, so it is kept to date and title the posts it lists
    — those uploaded afterwards — and never written as a fragment. There is
    therefore no ``fragment_id``, and no ``tier`` for the reason
    :class:`UploadResponse` has none.

    Attributes:
        status: Always ``"manifest"``.
        tier_ceiling: The ceiling the call was served under, echoed.
        external_id: The consumer-side identity of the upload, unchanged.
        source_type: Always ``substack``: the export the manifest belongs to.
        manifest_posts: How many joinable post rows the manifest held.
    """

    status: Literal["manifest"] = Field(
        description="The file was kept as an export manifest, not a fragment."
    )
    tier_ceiling: WireTierCeiling = Field(description="Ceiling the call ran at.")
    external_id: str = Field(description="Consumer-side upload identity.")
    source_type: Literal["substack"] = Field(
        description="The export the manifest belongs to."
    )
    manifest_posts: int = Field(
        ge=0, description="Joinable post rows the manifest held."
    )


class JobAcceptedResponse(_WireModel):
    """The durable handle returned when a long pipeline pass is accepted."""

    status: Literal["accepted"] = Field(description="The job was durably queued.")
    job_id: JobId = Field(description="Opaque server-generated job identifier.")
    state: Literal[JobState.QUEUED] = Field(description="Initial lifecycle state.")


class UploadStagedResponse(_WireModel):
    """An upload kept to be ingested once the vault is free (#2129).

    The second ``202`` body of ``POST /v1/uploads``, from contract 0.59. The
    vault content-mutation lock was held — a classify or link pass, another
    writer — so the upload was admitted by every gate that runs before that
    lock (the call's shape, the tier ceiling, the size caps) and kept, bytes
    and all. It is ingested when the lock frees, after every earlier upload of
    the same ``external_id``, and its outcome is read on
    ``GET /v1/jobs/{job_id}``: an :class:`UploadResponse` (or
    :class:`UploadManifestResponse`) as ``result``, or a ``failure_code`` for
    a refusal that could only be decided under the lock.

    Attributes:
        status: Always ``"staged"``.
        tier_ceiling: The ceiling the call was served under, echoed.
        external_id: The consumer-side identity of the upload, unchanged.
        job_id: The handle its outcome is read under.
    """

    status: Literal["staged"] = Field(
        description="The upload was kept and will be ingested when the vault frees."
    )
    tier_ceiling: WireTierCeiling = Field(description="Ceiling the call ran at.")
    external_id: str = Field(description="Consumer-side upload identity.")
    job_id: JobId = Field(description="Read the outcome on GET /v1/jobs/{job_id}.")


class UploadAcceptedResponse(
    RootModel[
        Annotated[
            UploadManifestResponse | UploadStagedResponse,
            Field(discriminator="status"),
        ]
    ]
):
    """Either ``202`` body of ``POST /v1/uploads``, told apart by ``status``.

    ``manifest`` since contract 0.33 (#2123); ``staged`` since 0.59 (#2129).
    A caller is only ever served the bodies its declared minor published.
    """


class JobStatusResponse(_WireModel):
    """The counts-only public projection of one consumer-bound pipeline job."""

    status: Literal["ok"] = Field(description="The status lookup succeeded.")
    job_id: JobId = Field(description="Opaque server-generated job identifier.")
    state: JobState = Field(description="Current lifecycle state.")
    result: (
        ClassificationResponse
        | LinkResponse
        | VoiceProfilesResponse
        | UploadResponse
        | UploadManifestResponse
        | None
    ) = Field(
        default=None,
        description=(
            "Counts-only result, present only after successful completion. "
            "A voice-profiles job (0.45+) carries VoiceProfilesResponse; a "
            "staged upload (0.59+) carries UploadResponse or "
            "UploadManifestResponse."
        ),
    )
    failure_code: JobFailureCode | None = Field(
        default=None,
        description=(
            "Why a failed job failed, when the code changes what the caller "
            "should do: request_key_rejected since contract 0.26 (replace the "
            "key), busy since 0.29 (resubmit), inference_unavailable since "
            "0.41 (final until the vault's operator adds a model or pool; do "
            "not resubmit), interrupted since 0.56, and for a staged upload "
            "privacy_refused, document_exists, unsupported_source and "
            "invalid_request since 0.59; null otherwise. Since contract 0.26."
        ),
    )


class ReflectionRequest(_WireModel):
    """A request for margin notes on exactly one source.

    Attributes:
        content: Inline text supplied by the caller — their own words, so no
            vault tier applies to it.
        entry_ref: A vault fragment reference instead. Resolving it is a read,
            so it is subject to the ceiling gate.
        max_notes: How many notes at most, bounded to ``[1, 10]`` inclusive.
        journal_external_id: With ``content``, the id the caller wrote this
            entry under with ``PUT /v1/journal-entries/{external_id}``. The
            vault then reads the entry beside notes other than itself, uses
            the labels it saved for it and holds past notes to its privacy
            level. Served from :data:`PAST_NOTES_SINCE_MINOR`. An id that
            names nothing, or an entry above the ceiling, is ignored without
            saying so: the answer never tells the two apart.
    """

    content: str | None = Field(default=None, description="Inline text to reflect on.")
    entry_ref: str | None = Field(
        default=None,
        description="Vault fragment reference to reflect on.",
    )
    max_notes: int = Field(
        default=_DEFAULT_WIRE_MAX_NOTES,
        ge=_MIN_NOTES,
        le=_MAX_NOTES,
        description="Maximum margin notes to return.",
    )
    journal_external_id: str | None = Field(
        default=None,
        description="The caller's own id for the entry in content (0.63+).",
    )

    @model_validator(mode="after")
    def _require_an_addressable_entry(self) -> Self:
        """Require ``journal_external_id`` to be usable, and beside ``content``.

        Returns:
            The validated request.

        Raises:
            ValueError: When the id is one no journal write could have been
                made under, or comes without ``content``: an ``entry_ref``
                already says which entry it is.
        """
        if self.journal_external_id is None:
            return self
        if self.content is None:
            raise ValueError("journal_external_id describes content")
        if not addressable_journal_id(self.journal_external_id):
            raise ValueError("journal_external_id must be an addressable journal id")
        return self

    @model_validator(mode="after")
    def _require_exactly_one_source(self) -> Self:
        """Require exactly one of ``content`` / ``entry_ref``.

        Both together is ambiguous, and the server must not silently rank one
        above the other: a client that believed ``entry_ref`` won while the
        server preferred ``content`` would be reflecting on the wrong text
        without either side noticing. Neither is a client bug, and answering it
        with an empty result would hide that bug behind a plausible response.

        A *blank* source is refused alongside a missing one. Checking only
        ``is None`` would admit ``content=""`` as a legitimate single source,
        so the request would pass validation and then be refused deeper in
        ``reflect_tool`` (``"no entry content supplied"``) — an avoidable
        round-trip, and an inconsistency with
        :class:`JournalUpsertRequest`, which already refuses blank ``content``
        at the boundary.

        Returns:
            The validated request.

        Raises:
            ValueError: When both sources are supplied, neither is, or the
                supplied one is blank.
        """
        if (self.content is None) == (self.entry_ref is None):
            raise ValueError("supply exactly one of content or entry_ref")
        supplied = self.content if self.content is not None else self.entry_ref
        if supplied is not None and not supplied.strip():
            raise ValueError("the supplied content or entry_ref is blank")
        return self


class PastNoteRelation(StrEnum):
    """Why a past note was read beside the entry.

    Kept in lock-step with :class:`creek.vault.past_notes.Relation`.

    Attributes:
        SAME_PLACE: It stands where the entry stands: the same frequency,
            phase and dosage.
        OTHER_DOSAGE: The same place on its other side, medicine beside toxic
            or toxic beside medicine.
        NEAREST: It shares some of the entry's labels or links.
    """

    SAME_PLACE = "same_place"
    OTHER_DOSAGE = "other_dosage"
    NEAREST = "nearest"


PastNoteDay = Annotated[date, Field(description="Day the past note was written.")]
"""A calendar day, as ``YYYY-MM-DD``."""


class PastNoteReference(_WireModel):
    """One of the owner's past notes, as a margin note leans on it.

    Attributes:
        fragment_id: The note's stable identity in the vault.
        external_id: The caller's own journal-entry id when the note is an
            entry this caller upserted; ``null`` otherwise.
        title: Its title; ``null`` for a journal page that was given none.
        written_on: The day it was written.
        relation: Why it was read beside the entry.
        quote: Words copied verbatim from it. Checked against the passage the
            model was sent; a reference whose words are not there is dropped.
    """

    fragment_id: str = Field(description="Stable vault-side fragment identity.")
    external_id: str | None = Field(
        description=(
            "The caller's own journal-entry external id when the past note is "
            "an entry this caller upserted; null otherwise."
        ),
    )
    title: str | None = Field(
        description="The past note's title; null for an untitled journal page."
    )
    written_on: PastNoteDay
    relation: PastNoteRelation = Field(description="Why it was read beside the entry.")
    quote: str = Field(description="Verbatim span copied from the past note.")


class ReflectionNote(_WireModel):
    """One margin note: a verbatim span, a kind, and the reflection itself.

    Attributes:
        quote: A span copied verbatim from the entry. The producing tool
            verifies this; a note whose quote is not verbatim is dropped rather
            than returned.
        kind: One of the seven :class:`NoteKind` values.
        note: The reflection, addressed to the writer in second person.
        past_note: The past note it draws on. Absent when it draws on none, and
            for a caller declaring a minor below
            :data:`PAST_NOTES_SINCE_MINOR`.
    """

    quote: str = Field(description="Verbatim span copied from the entry.")
    kind: NoteKind = Field(description="Margin-note kind.")
    note: str = Field(description="The reflection itself.")
    past_note: PastNoteReference | None = Field(
        default=None,
        description="Past note it draws on; absent when none. Since contract 0.63.",
    )


class CareResource(_WireModel):
    """A way to reach a human, named and contactable.

    Attributes:
        name: What the resource is called.
        contact: How to reach it. Required — a resource without a contact
            dead-ends the person reading it at the worst possible moment.
    """

    name: str = Field(description="Name of the care resource.")
    contact: str = Field(description="How to reach it; required.")


class CareSignal(_WireModel):
    """The structured "reach a human" envelope, mirroring the runtime constant.

    Validates :data:`creek.care.guardrail.CARE_SIGNAL` itself rather than an
    abridged copy of it, so the wire shape cannot fall behind the guardrail.

    Attributes:
        kind: The care guard that fired.
        message: Prose addressed to the person, not to the client.
        resources: At least one contactable resource. The signal never
            dead-ends.
    """

    kind: str = Field(description="The care guard that fired.")
    message: str = Field(description="Prose addressed to the person.")
    resources: list[CareResource] = Field(
        min_length=_MIN_CARE_RESOURCES,
        description="At least one contactable resource.",
    )


class ReflectionResponse(_WireModel):
    """Margin notes for one entry.

    Attributes:
        status: ``ok`` or ``empty``. ``escalate`` arrives as a
            :class:`CareEscalationResponse` instead.
        tier_ceiling: The caller's own declared ceiling, echoed.
        routed_tier: The tier the model call was keyed with. **Safe to expose,
            and provably so:** for every ceiling ``/v1`` permits and every
            :class:`~creek.models.PrivacyTier` that ceiling admits,
            ``routing_tier(ceiling, tier)`` equals
            ``CEILING_ROUTING_TIER[ceiling]``. It is a constant function of the
            caller's *own declared ceiling*, so it carries zero bits about the
            content's tier — the caller learns only what they themselves
            supplied. The invariant holds because ``routing_tier`` takes the
            more sensitive of the ceiling-derived tier and the content tier,
            and an admitted tier is by definition no more sensitive than its
            ceiling. It is pinned by
            ``test_routed_tier_is_a_constant_function_of_the_declared_ceiling``
            in ``tests/test_adepthood_contract_models.py``. **If that test ever
            fails, remove this field — do not relax the test.** A
            ``routed_tier`` that varies with content is a one-bit tier oracle
            over the whole corpus.
        notes: The margin notes; empty when ``status`` is ``empty``.
        essay: Optional free prose. Ungrounded by construction.
        essay_grounded: Required, and only ``False`` is admissible at 0.2.
        inference_source: The route that answered, one of ``pool:creek``,
            ``pool:attested:<vendor>``, ``request_key:<vendor>`` or ``local``
            (ADR-0016 Decision 1 item 11). Since contract 0.19, and omitted
            for a caller declaring an earlier minor. Also omitted — rather
            than guessed — on an answer this vocabulary does not label, which
            today is an operator's own cloud key on a self-hosted vault or an
            attested enclave (unreadable, and still off-device). The
            consumer's use for the field is to notice a route it did not
            expect, so a label the server cannot stand behind would be worse
            than none.
        voice: Which voice the notes were written in (#2126): ``owner`` when
            the owner's own style shaped them, ``higher_self`` otherwise.
            Since contract 0.35, and omitted for a caller declaring an earlier
            minor.
        related_threads: At most two :class:`RelatedThread` the entry belongs
            to (#2127). Absent when none qualifies, and for a caller declaring
            a minor below :data:`RELATED_SURFACES_SINCE_MINOR`.
        past_notes_unavailable: ``true`` when the vault could not look up past
            notes this time, so having none says nothing about the vault.
            Absent otherwise, and for a caller declaring a minor below
            :data:`PAST_NOTES_SINCE_MINOR`.
    """

    status: Literal[ReflectionStatus.OK, ReflectionStatus.EMPTY] = Field(
        description="ok or empty; escalate is CareEscalationResponse instead.",
    )
    tier_ceiling: WireTierCeiling = Field(description="Caller's declared ceiling.")
    routed_tier: WireTierCeiling = Field(
        description="Tier the call was keyed with; a function of tier_ceiling.",
    )
    notes: list[ReflectionNote] = Field(description="Margin notes; may be empty.")
    essay: str | None = Field(default=None, description="Optional free prose.")
    # ``Literal[False]`` rather than ``bool`` plus a validator, so the
    # constraint reaches the PUBLISHED schema as a ``const`` and not only the
    # running server. A bare ``bool`` here made
    # ``schemas/ReflectionResponse.schema.json`` looser than the code it
    # documents: a consumer validating against the bundle would have accepted
    # ``essay_grounded: true``, which the server rejects. Publishing a schema
    # weaker than the server is the exact drift this bundle exists to prevent.
    #
    # No grounded-essay path exists at contract 0.2: ``essay`` is free model
    # prose and is never verbatim-checked the way ``notes[].quote`` is, so a
    # ``True`` claim is a producer bug and a consumer that trusted it would
    # cite ungrounded text. Required with no default, so a producer must state
    # the claim rather than inherit it. Lifting this is a capability a consumer
    # can detect, so it needs a contract minor bump — not a quiet relaxation.
    essay_grounded: Literal[False] = Field(
        description="Required; only False is admissible at contract 0.2.",
    )
    # Contract 0.9 (#873). Optional and bounded. The route drops these two
    # keys when they are ``None`` -- and only these two, never ``essay``, whose
    # explicit ``null`` a 0.2 consumer has been reading since the contract
    # opened -- so a reflection with no admitted compiled neighbours is
    # byte-identical to what a 0.8 client already receives. Present only when
    # something qualified — which is the whole compatibility claim, and the
    # reason these are ``| None`` rather than defaulting to ``[]``: an empty
    # list is a *statement* that nothing qualified, and this contract does not
    # make that statement, because a vault that has never run ``creek link``
    # and one whose neighbours were all withheld above the ceiling must be
    # indistinguishable to the caller. Telling them apart would be a one-bit
    # oracle over the compiled layer.
    related_praxis: list[RelatedPraxis] | None = Field(
        default=None,
        max_length=_MAX_RELATED_PRAXIS,
        description="Praxis pages the entry contributed to; absent when none.",
    )
    related_eddies: list[RelatedEddy] | None = Field(
        default=None,
        max_length=_MAX_RELATED_EDDIES,
        description="Eddies the entry belongs to; absent when none.",
    )
    # Contract 0.36 (#2127). Dropped when ``None`` by the same ``_dumped``
    # rule as the two 0.9 fields, and ``None`` whenever the caller's minor
    # predates :data:`RELATED_SURFACES_SINCE_MINOR`.
    related_threads: list[RelatedThread] | None = Field(
        default=None,
        max_length=_MAX_RELATED_THREADS,
        description=_RELATED_THREADS_DESCRIPTION,
    )
    # Contract 0.19 (#1894). Dropped when ``None`` by the same ``_dumped``
    # rule the two 0.9 fields take, and for the same reason: every published
    # response schema is closed, so a caller validating its vendored 0.18
    # schema rejects the whole response on a key it never negotiated.
    inference_source: str | None = Field(
        default=None,
        pattern=INFERENCE_SOURCE_PATTERN,
        description=(
            "Route that answered: pool:creek, pool:attested:<vendor>, "
            "request_key:<vendor> or local. Since contract 0.19."
        ),
    )
    # Contract 0.35 (#2126). Dropped when ``None`` by the same ``_dumped``
    # rule as ``inference_source``, and ``None`` whenever the caller's minor
    # predates :data:`VOICE_SINCE_MINOR`.
    voice: ReplyVoice | None = Field(default=None, description=_VOICE_DESCRIPTION)
    # Contract 0.63 (#2288), dropped when ``None`` by the same rule.
    past_notes_unavailable: Literal[True] | None = Field(
        default=None,
        description="True when past notes could not be looked up; else absent.",
    )


class CareEscalationResponse(_WireModel):
    """A 200-shaped escalation: the care signal instead of model prose.

    Not an error, and there is no ``care_escalation`` member of
    :class:`ErrorCode`, because a person in acute distress must not have their
    response swallowed by a client's error path.

    Attributes:
        status: Pinned to :attr:`ReflectionStatus.ESCALATE`.
        tier_ceiling: The caller's own declared ceiling, echoed.
        reason: Which care guard fired.
        care_signal: The runtime :data:`creek.care.guardrail.CARE_SIGNAL`,
            whole.
    """

    status: Literal[ReflectionStatus.ESCALATE] = Field(
        description="Always escalate.",
    )
    tier_ceiling: WireTierCeiling = Field(description="Caller's declared ceiling.")
    reason: str = Field(description="Which care guard fired.")
    care_signal: CareSignal = Field(description="The runtime care signal, whole.")


class WheelFrequency(_WireModel):
    """One APTITUDE frequency's slice of the wheel.

    Attributes:
        name: The canonical frequency name from
            :data:`creek.generate.indexes.CANONICAL_FREQUENCY_NAMES`.
        count: Classified fragments at this frequency. A tally, so never
            negative.
        share: Fraction of *classified* fragments at this frequency, bounded to
            ``[0.0, 1.0]``.
    """

    name: str = Field(description="Canonical APTITUDE frequency name.")
    count: int = Field(ge=_MIN_COUNT, description="Classified fragments here.")
    share: float = Field(
        ge=_MIN_SHARE,
        le=_MAX_SHARE,
        description="Fraction of classified fragments at this frequency.",
    )


class WheelFrequencies(_WireModel):
    """All ten frequencies, as ten separate required fields.

    Ten declared fields rather than a mapping, on purpose. It is what makes the
    published JSON Schema say ``required: [F1 .. F10]`` — a consumer generating
    code from the schema gets ten guaranteed members instead of an open
    dictionary it has to defend against — and it fixes the emission order at
    the canonical one, so a diff of two wheels is a diff of numbers rather than
    of key ordering.

    Fields are declared in the order of
    :data:`creek.generate.indexes.CANONICAL_FREQUENCY_NAMES`. An eleventh
    frequency is a change to the shared ontology vocabulary — a contract change
    with a version bump — which is why ``extra="forbid"`` rejects one rather
    than passing it through.

    Attributes:
        F1: Agency.
        F2: Receptivity.
        F3: Self-Love / Power.
        F4: Community Love / Conformity.
        F5: Achievism.
        F6: Pluralism.
        F7: Integration.
        F8: True Self / Transcendence.
        F9: Unity.
        F10: Emptiness.
    """

    F1: WheelFrequency
    F2: WheelFrequency
    F3: WheelFrequency
    F4: WheelFrequency
    F5: WheelFrequency
    F6: WheelFrequency
    F7: WheelFrequency
    F8: WheelFrequency
    F9: WheelFrequency
    F10: WheelFrequency


class WheelResponse(_WireModel):
    """The aggregate APTITUDE frequency distribution of the admitted corpus.

    An empty corpus is an all-zero wheel with ``total_classified == 0``, not an
    error: a freshly-initialised vault is a legitimate state, and answering it
    with an error would make a client treat "new" as "broken".

    Attributes:
        status: Always ``"ok"``. Failure is an :class:`ErrorEnvelope`.
        tier_ceiling: The caller's own declared ceiling, echoed. Fragments
            above it were excluded from the tally.
        total_classified: Admitted fragments carrying a frequency.
        unclassified: Admitted fragments carrying no frequency yet.
        wheel: The ten frequency slices.
    """

    status: Literal["ok"] = Field(description="Always ok; failure is an error.")
    tier_ceiling: WireTierCeiling = Field(description="Caller's declared ceiling.")
    total_classified: int = Field(
        ge=_MIN_COUNT,
        description="Admitted fragments carrying a frequency.",
    )
    unclassified: int = Field(
        ge=_MIN_COUNT,
        description="Admitted fragments with no frequency yet.",
    )
    wheel: WheelFrequencies = Field(description="The ten frequency slices.")


# --------------------------------------------------------------------------
# Agent activity (#1968)
# --------------------------------------------------------------------------

AGENT_ACTIVITY_DEFAULT_LIMIT: Final[int] = 50
"""How many rows ``GET /v1/agent-activity`` returns when ``limit`` is absent."""

AGENT_ACTIVITY_MAX_LIMIT: Final[int] = 200
"""The most rows one ``GET /v1/agent-activity`` returns.

A clamp, not a refusal: ``limit=500`` is answered with two hundred rows. The
route is an activity card, not a log viewer, and a larger page would only make
the read behind it longer for a person who cannot use that many rows anyway.
"""

AGENT_ACTIVITY_MAX_CONSUMER_CHARS: Final[int] = 256
"""Upper bound on a row's ``consumer``: an identity stamp, never a sentence."""

_MAX_ACTIVITY_TOOL_CHARS: Final[int] = 128
"""Upper bound on a row's ``tool``: comfortably above the longest tool name."""

AGENT_ACTIVITY_CONSUMER_PATTERN: Final[str] = "^[^\u0000-\u001f\u007f]+$"
"""What a row's ``consumer`` may be made of: no control characters, no newlines.

Consumer stamps are operator-configured names or a credential's client id, so
the vocabulary is open; the pattern keeps it one printable line, so an entry
cannot smuggle a second line of text into a consumer's rendering.
"""

AGENT_ACTIVITY_TOOL_PATTERN: Final[str] = (
    "^(?:[a-z][a-z0-9_-]*(?:\\.[a-z0-9_-]+)*|<unregistered>)$"
)
"""What a row's ``tool`` may be: a dotted tool name, or the unregistered stamp.

Every tool writes a fixed, server-side dotted name (``creek.draft``,
``creek.voice-draft.read``), and an out-of-profile call for a name that is not
a registered tool is audited as ``<unregistered>``
(:data:`creek_mcp.server.UNREGISTERED_TOOL_AUDIT_NAME`). A pattern rather than
an enum so a new tool is not a contract change, and narrow enough that a tool
field can never carry prose: no space, no capital, no punctuation but ``.``,
``_`` and ``-``.
"""


class AgentActivityOutcome(StrEnum):
    """Whether one call got past the server's pre-dispatch gates.

    Closed at two members on purpose. The audit chain records a pre-dispatch
    refusal — an out-of-profile tool (#1964) or a remote ceiling above
    ``personal`` (#1968) — and records nothing about how a tool that *ran*
    answered: by the read-gate discipline (:mod:`creek_mcp.read_gate`), a tool
    logs the attempt before resolving its target and never the result, so the
    trail cannot answer "did consumer X read fragment F?". ``admitted``
    therefore means "dispatched to the tool", not "returned content", and
    the projection cannot say more without becoming that oracle.

    Attributes:
        ADMITTED: The call passed every pre-dispatch gate and reached its tool.
        REFUSED: The call was refused before any tool ran.
    """

    ADMITTED = "admitted"
    REFUSED = "refused"


class AgentActivityQuery(_WireModel):
    """The query string ``GET /v1/agent-activity`` accepts, and nothing else.

    Published as a model so the bounds a consumer reads and the bounds the
    server validates are one declaration. Closed like every wire model: an
    unknown parameter — a consumer filter, say — is ``invalid_request`` rather
    than silently ignored, because nothing is hidden by consumer.

    Attributes:
        limit: The most rows wanted, newest first. Values above
            :data:`AGENT_ACTIVITY_MAX_LIMIT` are clamped to it.
        since: An inclusive lower bound on ``at``, with an explicit offset. A
            ``since`` older than the log's first entry returns from the start.
    """

    limit: int = Field(
        default=AGENT_ACTIVITY_DEFAULT_LIMIT,
        ge=1,
        description=(
            "Most rows to return, newest first; values above "
            f"{AGENT_ACTIVITY_MAX_LIMIT} are clamped to {AGENT_ACTIVITY_MAX_LIMIT}."
        ),
    )
    since: AwareDatetime | None = Field(
        default=None,
        description="Inclusive lower bound on at, with an explicit UTC offset.",
    )


class AgentActivityRow(_WireModel):
    """One MCP call, reduced to who, what, when and whether.

    Four fields, and never a fifth. The audit entry behind a row also carries
    an argument summary, the caller's ceiling, write-side paths and fragment
    ids, and two hashes; none of them crosses, because each is either derived
    from what the caller sent or names an object in the vault.

    Attributes:
        consumer: The audit stamp — the bearer's consumer or the credential's
            client id — verbatim, so the app's own ``adepthood`` calls are
            labelled as such.
        tool: The tool name the entry was written under.
        at: When the call was audited, in UTC, to the whole second.
        outcome: Whether the call got past the pre-dispatch gates.
    """

    consumer: str = Field(
        min_length=1,
        max_length=AGENT_ACTIVITY_MAX_CONSUMER_CHARS,
        pattern=AGENT_ACTIVITY_CONSUMER_PATTERN,
        description="The audit stamp of the caller.",
    )
    tool: str = Field(
        max_length=_MAX_ACTIVITY_TOOL_CHARS,
        pattern=AGENT_ACTIVITY_TOOL_PATTERN,
        description="The tool the call asked for.",
    )
    at: AwareDatetime = Field(description="When the call was audited, UTC.")
    outcome: AgentActivityOutcome = Field(
        description="Whether the call got past the pre-dispatch gates.",
    )


class AgentActivityResponse(_WireModel):
    """The most recent MCP calls against this vault, newest first.

    Attributes:
        status: Always ``"ok"``. An empty or absent log is ``rows: []``, not
            an error.
        tier_ceiling: The caller's declared ceiling, echoed for uniformity.
            The route reads no content, so it filters nothing.
        skipped: How many lines of the log could not be projected — malformed
            JSON, a missing or out-of-pattern field, an outcome the closed
            enum cannot name. Counted over the whole log, because a line that
            cannot be read has no trustworthy instant to filter on.
        rows: At most :data:`AGENT_ACTIVITY_MAX_LIMIT` calls, newest first.
    """

    status: Literal["ok"] = Field(description="Always ok; failure is an error.")
    tier_ceiling: WireTierCeiling = Field(description="Caller's declared ceiling.")
    skipped: int = Field(
        ge=_MIN_COUNT,
        description="Log lines that could not be projected.",
    )
    rows: list[AgentActivityRow] = Field(
        max_length=AGENT_ACTIVITY_MAX_LIMIT,
        description="The most recent calls, newest first.",
    )


# --------------------------------------------------------------------------
# Access log (#2210)
# --------------------------------------------------------------------------

ACCESS_LOG_DEFAULT_LIMIT: Final[int] = 100
"""How many rows ``GET /v1/access-log`` returns when ``limit`` is absent."""

ACCESS_LOG_MAX_LIMIT: Final[int] = 500
"""The most rows one ``GET /v1/access-log`` returns; larger asks are clamped."""

ON_BEHALF_OF_PATTERN: Final[str] = "^[A-Za-z0-9_-]{1,128}$"
"""What ``X-Creek-On-Behalf-Of`` may be: an opaque id, never interpreted.

Letters, digits, ``_`` and ``-``, one to 128 of them: enough for any session
id, and nothing that could carry a sentence, a path or a second line.
"""

ACCESS_LOG_HASH_PATTERN: Final[str] = "^[0-9a-f]{64}$"
"""A hex SHA-256: a row's ``prev`` and the head's ``hash``."""

ACCESS_LOG_AT_PATTERN: Final[str] = (
    "^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$"
)
"""A row's ``at``: UTC, whole seconds, a literal ``Z``.

A string with a pattern rather than a datetime, so the exact characters the
vault hashed are the characters served, and a re-hash on the owner's device
reproduces the chain byte for byte.
"""


class AccessLogQuery(_WireModel):
    """The query string ``GET /v1/access-log`` accepts, and nothing else.

    Attributes:
        after: Return rows whose ``seq`` is greater than this; 0 from the start.
        limit: The most rows wanted; values above
            :data:`ACCESS_LOG_MAX_LIMIT` are clamped to it.
    """

    after: int = Field(
        default=0, ge=0, description="Return rows whose seq is greater than this."
    )
    limit: int = Field(
        default=ACCESS_LOG_DEFAULT_LIMIT,
        ge=1,
        description=(
            f"Most rows to return; values above {ACCESS_LOG_MAX_LIMIT} are "
            f"clamped to {ACCESS_LOG_MAX_LIMIT}."
        ),
    )


class AccessLogOutcome(StrEnum):
    """How the audited call ended, as far as the vault records it.

    Attributes:
        ADMITTED: The call reached its tool.
        REFUSED: The call was refused before any tool ran.
        ACCEPTED: A composition became a background job.
        COMPLETED: A background job finished.
    """

    ADMITTED = "admitted"
    REFUSED = "refused"
    ACCEPTED = "accepted"
    COMPLETED = "completed"


class AccessLogOperatorReason(StrEnum):
    """Why an operator grant was opened (#2213): a closed set.

    Attributes:
        OWNER_REQUESTED_SUPPORT: The owner asked for help that needs a read.
        SECURITY_INCIDENT: An incident response needs a read.
        OWNER_DATA_RECOVERY: The owner asked to recover their own data.
    """

    OWNER_REQUESTED_SUPPORT = "owner_requested_support"
    SECURITY_INCIDENT = "security_incident"
    OWNER_DATA_RECOVERY = "owner_data_recovery"


ACCESS_LOG_OPERATOR_REASON_SINCE_MINOR: Final[str] = "0.54"
"""First minor whose access rows may carry ``operator_reason`` (#2213).

Present only on a row written under an operator grant, which only a 0.54
issuer can mint; every other row is byte-identical to a 0.53 row.
"""


class AccessLogRow(_WireModel):
    """One audited request, in the published fields and no others.

    The chain covers exactly these fields: ``prev`` is the SHA-256 of the
    previous row's canonical JSON (sorted keys, no whitespace, ASCII escapes),
    so a reader holding the rows can re-check it without anything else.

    Attributes:
        seq: Position in the log, from 1, contiguous.
        at: When the call was audited.
        consumer: The audit stamp of the caller.
        tool: The tool the call reached or asked for.
        outcome: How the call ended.
        returns_content: Whether the answer may carry the owner's writing or
            prose derived from it.
        on_behalf_of: The session id the ``/v1`` caller asserted, or null.
        prev: SHA-256 of the previous row's line; zeroes for the first.
        operator_reason: Present only on a row written under an operator
            grant (``consumer`` is ``operator-grant:<id>``): why it was
            opened. Absent, never null, on every other row, and part of the
            hashed line when present. Since contract 0.54 (#2213).
    """

    seq: int = Field(ge=1, description="Position in the log, from 1.")
    at: str = Field(
        pattern=ACCESS_LOG_AT_PATTERN, description="When the call was audited, UTC."
    )
    consumer: str = Field(
        min_length=1,
        max_length=AGENT_ACTIVITY_MAX_CONSUMER_CHARS,
        pattern=AGENT_ACTIVITY_CONSUMER_PATTERN,
        description="The audit stamp of the caller.",
    )
    tool: str = Field(
        max_length=_MAX_ACTIVITY_TOOL_CHARS,
        pattern=AGENT_ACTIVITY_TOOL_PATTERN,
        description="The tool the call reached or asked for.",
    )
    outcome: AccessLogOutcome = Field(description="How the call ended.")
    returns_content: bool = Field(
        description="Whether the answer may carry the owner's writing."
    )
    on_behalf_of: str | None = Field(
        pattern=ON_BEHALF_OF_PATTERN,
        description="The session id the caller asserted, or null.",
    )
    prev: str = Field(
        pattern=ACCESS_LOG_HASH_PATTERN,
        description="SHA-256 of the previous row's canonical line.",
    )
    operator_reason: AccessLogOperatorReason | None = Field(
        default=None,
        description="Why the operator grant was opened; only on grant rows.",
    )


class AccessLogHead(_WireModel):
    """The head of the whole log, whatever page was asked for.

    Attributes:
        seq: The last row's ``seq``; 0 when the log is empty.
        hash: SHA-256 of the last row's canonical line; zeroes when empty.
    """

    seq: int = Field(ge=0, description="The last row's seq; 0 when empty.")
    hash: str = Field(
        pattern=ACCESS_LOG_HASH_PATTERN,
        description="SHA-256 of the last row's canonical line.",
    )


class AccessLogResponse(_WireModel):
    """One page of the access log, in ``seq`` order, and its head.

    Attributes:
        status: Always ``"ok"``.
        rows: At most :data:`ACCESS_LOG_MAX_LIMIT` rows after ``after``.
        head: The head of the whole log.
    """

    status: Literal["ok"] = Field(description="Always ok; failure is an error.")
    rows: list[AccessLogRow] = Field(
        max_length=ACCESS_LOG_MAX_LIMIT, description="Rows after the cursor, by seq."
    )
    head: AccessLogHead = Field(description="The head of the whole log.")


# --------------------------------------------------------------------------
# Owner export (#2033)
# --------------------------------------------------------------------------

EXPORT_DEFAULT_LIMIT: Final[int] = 50
"""How many items one ``GET /v1/export`` page holds when ``limit`` is absent."""

EXPORT_MAX_LIMIT: Final[int] = 200
"""The most items — documents and fragments together — one export page holds.

A clamp, not a refusal, as on ``GET /v1/agent-activity``: ``limit=5000`` is
answered with two hundred items and a ``next_cursor``. Paging is how a client
gets the rest, so a larger page buys nothing but a longer request.
"""

EXPORT_PAGE_CONTENT_BYTES: Final[int] = 10 * 1024 * 1024
"""The most raw content bytes one export page carries: 10 MiB.

Counted before encoding — a document's bytes, a fragment file's bytes — so the
base64 body is at most four thirds of it. Equal to the upload route's decoded
cap (``creek_mcp.tools.upload.MAX_UPLOAD_BYTES``), so every document the vault
accepted through ``POST /v1/uploads`` fits on a page of its own. An item larger
than this is still listed, with ``content_included: false`` and no content,
rather than dropped.
"""

EXPORT_CURSOR_PATTERN: Final[str] = "^[df]-[0-9a-f]{64}$"
"""A cursor: the kind of the last item visited and that item's order key.

``d`` for a staged document or ``f`` for a fragment, then the SHA-256 hex
digest the export is ordered by. A digest rather than a name, so a cursor —
which travels in a URL and so in every access log, client log and proxy that
sees one — carries no filename, external id or title.
"""

EXPORT_DOCUMENT_ID_PATTERN: Final[str] = "^[A-Za-z0-9._-]{1,128}$"
"""A staged document's name: ``safe_stem(external_id)`` plus its sanitised suffix.

The names ``creek.upload`` mints are made of exactly this alphabet
(:mod:`creek_mcp.staged_names`), so a consumer that kept the ``external_id`` it
uploaded under can recompute the name and join it back to its own record of the
original filename.
"""

_MAX_EXPORT_FRAGMENT_ID_CHARS: Final[int] = 512
"""Upper bound on an exported ``fragment_id``."""

_EXPORT_FREQUENCY_PATTERN: Final[str] = "^(?:F(?:[1-9]|10)|unclassified)$"
"""A fragment's primary APTITUDE frequency code, or ``unclassified``."""

_EXPORT_LABEL_PATTERN: Final[str] = "^[a-z][a-z_]{0,31}$"
"""A closed-vocabulary label value: a wavelength phase or a source platform."""

_SHA256_PATTERN: Final[str] = "^[0-9a-f]{64}$"
"""A lower-case hex SHA-256 digest."""


class ExportTier(StrEnum):
    """The privacy tier an exported fragment carries — every tier there is.

    The one place on ``/v1`` where ``intimate`` is a constructible value, and
    deliberately a separate enum from :class:`WireTierCeiling` rather than a
    widening of it: every other position keeps its two-member vocabulary, so a
    ceiling, a journal tier or a ``routed_tier`` still cannot say ``intimate``.
    This enum is reachable only on the owner-only export.

    Attributes:
        OPEN: Openly publishable content.
        PERSONAL: Personal content.
        INTIMATE: The owner's most private content, exported to the owner.
        UNCLASSIFIED: Not yet classified.
    """

    OPEN = "open"
    PERSONAL = "personal"
    INTIMATE = "intimate"
    UNCLASSIFIED = "unclassified"


class ExportQuery(_WireModel):
    """The query string ``GET /v1/export`` accepts, and nothing else.

    Attributes:
        cursor: The ``next_cursor`` of the previous page, verbatim, or absent
            for the first page. Opaque: it is derived from the disk alone, so
            it is stable across restarts, and a client must never build one.
        limit: The most items wanted on this page. Values above
            :data:`EXPORT_MAX_LIMIT` are clamped to it.
    """

    cursor: str | None = Field(
        default=None,
        pattern=EXPORT_CURSOR_PATTERN,
        description="The previous page's next_cursor, verbatim; absent first.",
    )
    limit: int = Field(
        default=EXPORT_DEFAULT_LIMIT,
        ge=1,
        description=(
            "Most items to return; values above "
            f"{EXPORT_MAX_LIMIT} are clamped to {EXPORT_MAX_LIMIT}."
        ),
    )


class ExportDocument(_WireModel):
    """One staged document — an upload or an attachment — as the vault holds it.

    Attributes:
        document_id: The staged name, ``safe_stem(external_id)`` plus suffix.
        size_bytes: The staged file's size.
        sha256: The digest of ``content_base64``'s bytes, or ``None`` when the
            content is not included.
        content_base64: The original bytes, base64-encoded, or ``None`` when
            the document is larger than :data:`EXPORT_PAGE_CONTENT_BYTES`.
        content_included: Whether ``content_base64`` carries the document.
    """

    document_id: str = Field(
        pattern=EXPORT_DOCUMENT_ID_PATTERN,
        description="The staged document name.",
    )
    size_bytes: int = Field(ge=_MIN_COUNT, description="The staged file size.")
    sha256: str | None = Field(
        pattern=_SHA256_PATTERN,
        description="SHA-256 of the included bytes; null when not included.",
    )
    content_base64: str | None = Field(
        description="The original bytes, base64; null when not included.",
    )
    content_included: bool = Field(
        description="False only when the document exceeds the page budget.",
    )


class ExportFragment(_WireModel):
    """One classified fragment, with its tier, labels and stored file.

    Attributes:
        fragment_id: The fragment's id.
        tier: Its privacy tier — any tier, ``intimate`` included.
        frequency: Its primary APTITUDE frequency code.
        phase: Its Archetypal Wavelength phase.
        source_platform: The platform its source came from.
        document_id: The staged document it was ingested from, or ``None``
            when it came from anywhere else.
        markdown: The fragment file verbatim — frontmatter and body — or
            ``None`` when it exceeds :data:`EXPORT_PAGE_CONTENT_BYTES`.
        content_included: Whether ``markdown`` carries the file.
    """

    fragment_id: str = Field(
        min_length=1,
        max_length=_MAX_EXPORT_FRAGMENT_ID_CHARS,
        description="The fragment id.",
    )
    tier: ExportTier = Field(description="The fragment's privacy tier.")
    frequency: str = Field(
        pattern=_EXPORT_FREQUENCY_PATTERN,
        description="Primary APTITUDE frequency code.",
    )
    phase: str = Field(
        pattern=_EXPORT_LABEL_PATTERN,
        description="Archetypal Wavelength phase.",
    )
    source_platform: str = Field(
        pattern=_EXPORT_LABEL_PATTERN,
        description="The platform the fragment's source came from.",
    )
    document_id: str | None = Field(
        pattern=EXPORT_DOCUMENT_ID_PATTERN,
        description="The staged document it came from, or null.",
    )
    markdown: str | None = Field(
        description="The fragment file verbatim; null when not included.",
    )
    content_included: bool = Field(
        description="False only when the fragment exceeds the page budget.",
    )


class ExportResponse(_WireModel):
    """One page of the owner's vault-held content.

    Documents come first, then fragments, each ordered by the SHA-256 of its
    on-disk key (a document's ``document_id``, a fragment's vault-relative
    path) — deterministic and restart-stable, but deliberately not
    alphabetical, so the cursor need not spell a name. A page may hold both
    kinds at the boundary.

    Attributes:
        status: Always ``"ok"``. An empty vault is two empty lists.
        documents: Staged documents on this page.
        fragments: Fragments on this page.
        skipped: Files on this page that claimed to be fragments, or might
            have been, but could not be read or validated. Counted rather
            than dropped silently.
        next_cursor: Where the next page starts, or ``None`` on the last page.
    """

    status: Literal["ok"] = Field(description="Always ok; failure is an error.")
    documents: list[ExportDocument] = Field(
        max_length=EXPORT_MAX_LIMIT,
        description="Staged documents on this page, in export order.",
    )
    fragments: list[ExportFragment] = Field(
        max_length=EXPORT_MAX_LIMIT,
        description="Fragments on this page, in export order.",
    )
    skipped: int = Field(
        ge=_MIN_COUNT,
        description="Unreadable fragment files on this page.",
    )
    next_cursor: str | None = Field(
        pattern=EXPORT_CURSOR_PATTERN,
        description="Cursor for the next page; null on the last page.",
    )


# --------------------------------------------------------------------------
# Pipeline status (#2124)
# --------------------------------------------------------------------------

PIPELINE_STATUS_SINCE_MINOR: Final[str] = "0.34"
"""First minor that serves ``GET /v1/pipeline/status`` (#2124).

The route joins the ``pipeline`` capability, which was published at
:data:`_PIPELINE_MINOR`, so the capability gate alone would serve it to a
caller pinned to a minor that never documented it. The route therefore
declares this minor of its own (:attr:`creek_mcp.api.routes.RouteSpec.since_minor`)
and a caller below it is refused ``incompatible_version``, as for any route
that predates the caller's vendored contract. It is a literal for the reason
:data:`_UPLOAD_MINOR` is.
"""

PIPELINE_TOTALS_SINCE_MINOR: Final[str] = "0.37"
"""First minor whose ``GET /v1/pipeline/status`` body carries ``totals`` (#2147).

The route itself stays a :data:`PIPELINE_STATUS_SINCE_MINOR` route. A caller
declaring ``0.34`` to ``0.36`` vendored a closed ``PipelineStatusResponse``
without the key, so it is served the body its minor published, byte for byte,
and the totals are not computed for it. It is a literal for the reason
:data:`_UPLOAD_MINOR` is.
"""

PIPELINE_VOICE_JOBS_SINCE_MINOR: Final[str] = "0.62"
"""First minor whose ``GET /v1/pipeline/status`` lists voice jobs (#2359).

A caller declaring an earlier minor vendored a closed ``kind`` that cannot name
one, so its voice jobs are left out of ``jobs`` before the list is capped. It is
a literal for the reason :data:`_UPLOAD_MINOR` is.
"""

PIPELINE_COMMAND_LINE_ONLY_SINCE_MINOR: Final[str] = "0.68"
"""First minor whose folder rows may carry ``command_line_only`` (#2611).

A caller declaring an earlier minor vendored a closed ``PipelineFolderStatus``
without the key, so it is served the rows its minor published, byte for byte. It
is a literal for the reason :data:`_UPLOAD_MINOR` is.
"""

PIPELINE_STATUS_DEFAULT_LIMIT: Final[int] = 50
"""How many documents ``GET /v1/pipeline/status`` returns when ``limit`` is absent."""

PIPELINE_STATUS_MAX_LIMIT: Final[int] = 200
"""The most documents one status read returns; larger values are clamped."""

PIPELINE_STATUS_MAX_JOBS: Final[int] = 10
"""The most durable jobs one status read lists, newest first."""

_MAX_FOLDER_PATH_CHARS: Final[int] = 128
"""Upper bound on a folder path: the deepest scaffold folder is far shorter."""

_MAX_FRAGMENT_PATH_CHARS: Final[int] = 1024
"""Upper bound on a vault-relative fragment path."""

_MAX_PIPELINE_FOLDERS: Final[int] = 256
"""Upper bound on the folder list: the scaffold holds a few dozen folders."""

FOLDER_PATH_PATTERN: Final[str] = r"^(?:0[1-9]|1[01])-[A-Za-z-]+(?:/[A-Za-z0-9-]+)*$"
"""A scaffolded ontology folder: a numbered root and plain segments, no dots."""

FOLDER_WRITER_PATTERN: Final[str] = r"^[a-z][a-z0-9_-]*(?:\.[a-z0-9_-]+)*$"
"""A writer name: a dotted lower-case subsystem name, never prose."""

FRAGMENT_PATH_PATTERN: Final[str] = (
    r"^(?:01-Fragments|11-Other-Authors)/(?:[^/\x00-\x1f]+/)*[^/\x00-\x1f]+\.md$"
)
"""A live fragment's vault-relative path: a ``.md`` file where ingest files one.

That is ``01-Fragments`` for the owner's own material and ``11-Other-Authors``
for a note whose frontmatter names its ``source.author_slug`` (#2125). A
fragment soft-tombed into ``10-Liminal/Orphaned`` is not live and has no path.
"""


class PipelineStage(StrEnum):
    """A stage a document can have been through, in pipeline order.

    Attributes:
        INGESTED: The upload landed as one or more fragments.
        CLASSIFIED: A classify pass ran over the vault after it landed.
        PRAXIS_SCANNED: The praxis passes ran (inside classify): the model's
            verdict (since contract 0.43), then the ``04-Praxis`` page
            post-pass.
        LINKED_EMBEDDINGS: The ``embeddings`` linker stage ran after it landed.
        LINKED_EDDIES: The ``eddies`` linker stage ran after it landed.
        LINKED_THREADS: The ``threads`` linker stage ran after it landed.
    """

    INGESTED = "ingested"
    CLASSIFIED = "classified"
    PRAXIS_SCANNED = "praxis_scanned"
    LINKED_EMBEDDINGS = "linked:embeddings"
    LINKED_EDDIES = "linked:eddies"
    LINKED_THREADS = "linked:threads"


class PipelineStageOutcome(StrEnum):
    """How the pass behind one stage row ended.

    Attributes:
        OK: Completed with nothing left over.
        PARTIAL: Completed, but left work a retry of the same stage picks up.
        FAILED: Refused before it did its work; no later pass has succeeded.
    """

    OK = "ok"
    PARTIAL = "partial"
    FAILED = "failed"


class FolderWriterlessReason(StrEnum):
    """Why a scaffolded folder has no writer, so an empty one says why.

    Attributes:
        CONTAINER: A grouping folder; notes are filed into its subfolders.
        OWNER_CURATED: Material the owner places by hand; no stage writes it.
        INDEXED_AT_PARENT: The stage covering this topic files one index in
            the parent folder instead.
        TEMPLATE_EXAMPLE: A scaffold example of a layout, never filled.
    """

    CONTAINER = "container"
    OWNER_CURATED = "owner_curated"
    INDEXED_AT_PARENT = "indexed_at_parent"
    TEMPLATE_EXAMPLE = "template_example"


class FolderCommandLineOnlyReason(StrEnum):
    """Why only a ``creek`` command on the vault's machine fills a folder (#2611).

    Attributes:
        NO_REMOTE_COMMAND: Its writer is a command with no ``/v1`` route and no
            MCP tool.
        ABOVE_REMOTE_CEILING: It takes only what is saved above ``personal``,
            and no remote caller may declare a ceiling that high.
        NEEDS_WHOLE_SOURCE: It fills when Creek reads a whole folder again and
            finds a file gone; a managed vault is sent one document at a time.
    """

    NO_REMOTE_COMMAND = "no_remote_command"
    ABOVE_REMOTE_CEILING = "above_remote_ceiling"
    NEEDS_WHOLE_SOURCE = "needs_whole_source"


class PipelineStatusQuery(_WireModel):
    """The query string ``GET /v1/pipeline/status`` accepts, and nothing else.

    Attributes:
        limit: The most documents wanted, most recently landed first. Values
            above :data:`PIPELINE_STATUS_MAX_LIMIT` are clamped to it.
    """

    limit: int = Field(
        default=PIPELINE_STATUS_DEFAULT_LIMIT,
        ge=1,
        description=(
            "Most documents to return, most recent first; values above "
            f"{PIPELINE_STATUS_MAX_LIMIT} are clamped to {PIPELINE_STATUS_MAX_LIMIT}."
        ),
    )


class PipelineFolderStatus(_WireModel):
    """One scaffolded ontology folder: how much it holds, and what fills it.

    Attributes:
        path: The vault-relative folder path.
        count: Notes attributed to this folder, every tier counted. A note
            counts toward the deepest scaffolded folder holding it, so a nested
            scaffolded folder is never counted twice.
        last_written_at: The newest such note's modification time, or ``None``
            when the folder holds none.
        writer: The subsystem that writes here, or ``None``.
        writer_reason: Why nothing writes here, or ``None`` when ``writer``
            is set. Exactly one of the two is non-null.
        command_line_only: Why only a ``creek`` command makes ``writer`` fill
            this folder. A managed vault has no command line, so there the
            folder stays empty. Absent, never ``null``, on every other row, and
            on every row for a caller declaring a minor below
            :data:`PIPELINE_COMMAND_LINE_ONLY_SINCE_MINOR`.
    """

    path: str = Field(
        max_length=_MAX_FOLDER_PATH_CHARS,
        pattern=FOLDER_PATH_PATTERN,
        description="Vault-relative folder path.",
    )
    count: int = Field(ge=_MIN_COUNT, description="Notes held, every tier counted.")
    last_written_at: AwareDatetime | None = Field(
        description="Newest note's modification time, UTC; null when empty.",
    )
    writer: str | None = Field(
        pattern=FOLDER_WRITER_PATTERN,
        description="The subsystem that writes here; null when none does.",
    )
    writer_reason: FolderWriterlessReason | None = Field(
        description="Why nothing writes here; null when writer is set.",
    )
    command_line_only: FolderCommandLineOnlyReason | None = Field(
        default=None,
        description=(
            "Why only a creek command fills this folder, so a managed vault never "
            "does; absent when /v1 or MCP can fill it too, or nothing does. "
            "Since 0.68."
        ),
    )


class PipelineStageRecord(_WireModel):
    """One stage a document has been through.

    Attributes:
        stage: Which stage.
        at: When it finished (for ``ingested``, when the upload landed).
        outcome: How it ended.
    """

    stage: PipelineStage = Field(description="Which stage.")
    at: AwareDatetime = Field(description="When the stage finished, UTC.")
    outcome: PipelineStageOutcome = Field(description="How the stage ended.")


class PipelineDocumentStatus(_WireModel):
    """One document this caller uploaded, and the stages it has been through.

    Attributes:
        external_id: The caller's own idempotency key for the upload.
        filename: The filename the caller sent.
        fragment_path: The first fragment's vault-relative path. Nullable in
            the schema, but a document with an unresolvable fragment is
            withheld (its tier cannot be proven), so a listed one names it.
        fragment_count: How many fragments the upload produced.
        stages: ``ingested`` first, then each later stage that has covered the
            document, in pipeline order. A stage not yet run is absent.
    """

    external_id: str = Field(
        min_length=1,
        max_length=MAX_EXTERNAL_ID_CHARS,
        description="The caller's idempotency key for the upload.",
    )
    filename: str = Field(
        min_length=1,
        max_length=MAX_FILENAME_CHARS,
        description="The filename the caller sent.",
    )
    fragment_path: str | None = Field(
        max_length=_MAX_FRAGMENT_PATH_CHARS,
        pattern=FRAGMENT_PATH_PATTERN,
        description="The first fragment's vault-relative path; null when gone.",
    )
    fragment_count: int = Field(ge=1, description="Fragments the upload produced.")
    stages: list[PipelineStageRecord] = Field(
        min_length=1,
        max_length=len(PipelineStage),
        description="Stages the document has been through, in pipeline order.",
    )


class PipelineJobSummary(_WireModel):
    """One of this caller's durable pipeline jobs, counts-free.

    Attributes:
        job_id: The job's opaque id, as ``GET /v1/jobs/{job_id}`` takes it.
        kind: ``classification``, ``link`` or, since contract 0.62 (#2359),
            ``voice``.
        method: The method the job runs; a voice job's is ``voice``.
        state: Its lifecycle state, read without side effects: a queued or
            running job no live worker owns reads ``failed``, as
            ``GET /v1/jobs/{job_id}`` would record it.
        failure_code: Why a failed job failed, when the code changes what the
            caller should do or say; the same closed vocabulary, served by
            the same per-minor rule, as ``GET /v1/jobs/{job_id}``.
        updated_at: When the job record last changed.
    """

    job_id: JobId = Field(description="Opaque server-generated job identifier.")
    kind: Literal["classification", "link", "voice"] = Field(
        description="What the job runs; voice since contract 0.62."
    )
    method: ClassificationMethod | LinkMethod | Literal["voice"] = Field(
        description="The job's method; voice for a voice job."
    )
    state: JobState = Field(description="Current lifecycle state.")
    failure_code: JobFailureCode | None = Field(
        description=(
            "Why a failed job failed, when the code changes what the caller "
            "should do: request_key_rejected, busy, or inference_unavailable "
            "since contract 0.41 (do not resubmit); null otherwise."
        ),
    )
    updated_at: AwareDatetime = Field(description="When the record last changed.")


class PipelineStageTotal(_WireModel):
    """How many of the caller's documents one stage has reached (#2147).

    The three counts are disjoint: each document is counted at most once per
    stage, under the outcome its own ``stages`` row would carry. What is left
    of :attr:`PipelineTotals.documents` after all three is the number the
    stage has not run over yet.

    Attributes:
        stage: Which stage.
        covered: Documents a pass of this stage ran over and finished ``ok``.
            For ``ingested`` this is every document.
        partial: Documents whose covering pass finished ``partial``.
        failed: Documents whose only covering passes ``failed``.
    """

    stage: PipelineStage = Field(description="Which stage.")
    covered: int = Field(
        ge=_MIN_COUNT, description="Documents the stage covered with outcome ok."
    )
    partial: int = Field(
        ge=_MIN_COUNT, description="Documents whose covering pass ended partial."
    )
    failed: int = Field(
        ge=_MIN_COUNT, description="Documents whose covering passes all failed."
    )


class PipelineTotals(_WireModel):
    """Stage counts over every document this caller uploaded (#2147).

    Counted over the whole corpus, whatever ``limit`` asked for and whatever
    the ceiling admits: a count names nothing. It carries no filename, id or
    path.

    Attributes:
        documents: Every upload document of this caller, every tier counted.
            One document per ``external_id``, however many fragments it made.
        stages: One row per :class:`PipelineStage`, in pipeline order, listed
            even at zero so a stage is never inferred from its absence.
    """

    documents: int = Field(
        ge=_MIN_COUNT,
        description="Every document this caller uploaded, every tier counted.",
    )
    stages: list[PipelineStageTotal] = Field(
        min_length=len(PipelineStage),
        max_length=len(PipelineStage),
        description="One row per stage, in pipeline order, zero rows included.",
    )


class PipelineStatusResponse(_WireModel):
    """What the pipeline has done: per folder, per document, per job.

    Read-only: computing it triggers no stage and writes nothing.

    Attributes:
        status: Always ``"ok"``.
        tier_ceiling: The caller's declared ceiling.
        folders: Every scaffolded ontology folder, in path order, including
            empty and writerless ones.
        documents: This caller's most recently landed uploads, newest first,
            at most the requested ``limit``. A document with any fragment above
            the ceiling is withheld, never named.
        documents_withheld: How many of the requested documents were withheld
            for the ceiling. Counted so a short page is not read as complete.
        jobs: This caller's most recent durable pipeline jobs, newest first.
            Voice jobs are among them for a caller declaring
            :data:`PIPELINE_VOICE_JOBS_SINCE_MINOR` or later.
        totals: Stage counts over every document of this caller, not only the
            listed page. Always present for a caller declaring
            :data:`PIPELINE_TOTALS_SINCE_MINOR` or later; omitted, never sent
            ``null``, for an earlier one.
    """

    status: Literal["ok"] = Field(description="Always ok; failure is an error.")
    tier_ceiling: WireTierCeiling = Field(description="Caller's declared ceiling.")
    folders: list[PipelineFolderStatus] = Field(
        max_length=_MAX_PIPELINE_FOLDERS,
        description="Every scaffolded ontology folder, in path order.",
    )
    documents: list[PipelineDocumentStatus] = Field(
        max_length=PIPELINE_STATUS_MAX_LIMIT,
        description="This caller's most recent uploads, newest first.",
    )
    documents_withheld: int = Field(
        ge=_MIN_COUNT,
        description="Requested documents withheld because of the ceiling.",
    )
    jobs: list[PipelineJobSummary] = Field(
        max_length=PIPELINE_STATUS_MAX_JOBS,
        description="This caller's most recent durable pipeline jobs.",
    )
    # Contract 0.37 (#2147). Dropped when ``None`` by the handler, and ``None``
    # whenever the caller's minor predates :data:`PIPELINE_TOTALS_SINCE_MINOR`:
    # every published response schema is closed, so a caller validating its
    # vendored 0.36 schema would reject the whole body on a key it never
    # negotiated.
    totals: PipelineTotals | None = Field(
        default=None,
        description=(
            "Stage counts over every document of this caller, whatever the "
            "limit; absent below contract 0.37."
        ),
    )


class NotApplicableExample(_WireModel):
    """Marks a fixture-matrix cell that has no response shape to document.

    The published example matrix is 5 capabilities x 7 states. Four of those
    cells — care escalation for ``capabilities``, ``journal-upsert``, ``wheel``
    and ``upload`` — are *structurally* unreachable: the acute-distress guard runs
    only inside :func:`creek_mcp.tools.reflect.reflect_tool`, so no other
    capability can ever escalate.

    Both alternatives were worse. Fabricating a care-escalation response for
    those cells would publish a shape the server can never emit, and a consumer
    would write handling code for a branch that cannot be taken. Omitting the
    cells would break the rectangular matrix, and a hole in a matrix reads as
    "not documented yet" rather than "cannot happen" — which is exactly the
    distinction a cross-repo consumer needs.

    So the cell is filled with an explicit, machine-checkable statement of
    unreachability that says *why*.

    Attributes:
        unreachable: ``Literal[True]``. The claim is the whole point of the
            model, so the schema admits no other value.
        reason: Why this cell cannot occur.
    """

    unreachable: Literal[True] = Field(
        description="Always true; this cell has no reachable response shape.",
    )
    reason: str = Field(description="Why this cell is structurally unreachable.")


CONTRACT_MODELS: Final[dict[str, type[BaseModel]]] = {
    "ReadingCandidate": ReadingCandidate,
    "ReadingRecommendation": ReadingRecommendation,
    "ReadingRecommendationRequest": ReadingRecommendationRequest,
    "ReadingRecommendationResponse": ReadingRecommendationResponse,
    "ReadingSource": ReadingSource,
    "CompletionCandidate": CompletionCandidate,
    "CompletionCheckRequest": CompletionCheckRequest,
    "CompletionCheckResponse": CompletionCheckResponse,
    "CompletionHit": CompletionHit,
    "AccessLogHead": AccessLogHead,
    "AccessLogQuery": AccessLogQuery,
    "AccessLogResponse": AccessLogResponse,
    "AccessLogRow": AccessLogRow,
    "AgentActivityQuery": AgentActivityQuery,
    "AgentActivityResponse": AgentActivityResponse,
    "AgentActivityRow": AgentActivityRow,
    "AgentMcpDiscovery": AgentMcpDiscovery,
    "CapabilitiesResponse": CapabilitiesResponse,
    "CareEscalationResponse": CareEscalationResponse,
    "CareResource": CareResource,
    "CareSignal": CareSignal,
    "ClassificationRequest": ClassificationRequest,
    "ClassificationResponse": ClassificationResponse,
    "DriveAuthorizationExchangeRequest": DriveAuthorizationExchangeRequest,
    "DriveAuthorizationRequest": DriveAuthorizationRequest,
    "DriveAuthorizationResponse": DriveAuthorizationResponse,
    "DriveConnectorStatusResponse": DriveConnectorStatusResponse,
    "DriveDisconnectResponse": DriveDisconnectResponse,
    "DriveSyncResponse": DriveSyncResponse,
    "ErrorEnvelope": ErrorEnvelope,
    "ExportDocument": ExportDocument,
    "ExportFragment": ExportFragment,
    "ExportQuery": ExportQuery,
    "ExportResponse": ExportResponse,
    "JournalUpsertRequest": JournalUpsertRequest,
    "JournalUpsertResponse": JournalUpsertResponse,
    "JournalWithdrawQuery": JournalWithdrawQuery,
    "JournalWithdrawResponse": JournalWithdrawResponse,
    "JobAcceptedResponse": JobAcceptedResponse,
    "JobStatusResponse": JobStatusResponse,
    "LetterCourseNote": LetterCourseNote,
    "LetterNote": LetterNote,
    "LetterPastNote": LetterPastNote,
    "LetterRequest": LetterRequest,
    "LetterResponse": LetterResponse,
    "LinkRequest": LinkRequest,
    "LinkResponse": LinkResponse,
    "NotApplicableExample": NotApplicableExample,
    "PipelineDocumentStatus": PipelineDocumentStatus,
    "PipelineFolderStatus": PipelineFolderStatus,
    "PipelineJobSummary": PipelineJobSummary,
    "PipelineStageRecord": PipelineStageRecord,
    "PipelineStageTotal": PipelineStageTotal,
    "PipelineStatusQuery": PipelineStatusQuery,
    "PipelineStatusResponse": PipelineStatusResponse,
    "PipelineTotals": PipelineTotals,
    "PraxisListResponse": PraxisListResponse,
    "PraxisPageResponse": PraxisPageResponse,
    "PraxisSourceRef": PraxisSourceRef,
    "PraxisSummary": PraxisSummary,
    "PraxisWireDerivation": PraxisWireDerivation,
    "PastNoteReference": PastNoteReference,
    "ReflectionNote": ReflectionNote,
    "ReflectionRequest": ReflectionRequest,
    "ReflectionResponse": ReflectionResponse,
    "RelatedEddy": RelatedEddy,
    "RelatedPraxis": RelatedPraxis,
    "RelatedThread": RelatedThread,
    "StandInCategoryCount": StandInCategoryCount,
    "StandInResetRequest": StandInResetRequest,
    "StandInResetResponse": StandInResetResponse,
    "TierModel": TierModel,
    "UploadAcceptedResponse": UploadAcceptedResponse,
    "UploadBundleMember": UploadBundleMember,
    "UploadBundleMemberResult": UploadBundleMemberResult,
    "UploadBundleRequest": UploadBundleRequest,
    "UploadBundleResponse": UploadBundleResponse,
    "UploadManifestResponse": UploadManifestResponse,
    "UploadRequest": UploadRequest,
    "UploadResponse": UploadResponse,
    "UploadStagedResponse": UploadStagedResponse,
    "VaultState": VaultState,
    "VoiceDraftAttribution": VoiceDraftAttribution,
    "VoiceDraftDeleteResponse": VoiceDraftDeleteResponse,
    "VoiceDraftReadResponse": VoiceDraftReadResponse,
    "VoiceDraftUpsertRequest": VoiceDraftUpsertRequest,
    "VoiceDraftUpsertResponse": VoiceDraftUpsertResponse,
    "VoiceProfilesResponse": VoiceProfilesResponse,
    "WheelFrequencies": WheelFrequencies,
    "WheelFrequency": WheelFrequency,
    "WheelResponse": WheelResponse,
}
"""Every published model, keyed by its own class name.

The key is the class name because the bundle manifest and the schema filenames
reference models by name; keying on anything else would let a rename land
without the published artifacts noticing. :mod:`creek_mcp.api.bundle` walks this
mapping to emit ``schemas/<name>.schema.json``, so a model added here is
published automatically and a model removed here disappears from the bundle —
in both cases turning the committed-bundle round-trip test red until the bundle
is regenerated.
"""
