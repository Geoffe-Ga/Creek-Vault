"""Contract-model guardrails for the Adepthood HTTP application API (#1072).

The ``/v1`` surface Adepthood consumes is *remote by construction*: every call
arrives over the network transport, and that transport is already capped at
``personal`` by ``creek_mcp.policy.REMOTE_ADMITTED_CEILINGS``.
:mod:`creek_mcp.api.models` is the wire vocabulary for that surface -- a
framework-free Pydantic layer that #1074 can mount behind whichever HTTP
framework it picks without renegotiating a single field name.

These tests *are* the contract, not a description of one. Twelve groups, each
pinning a property the cross-repo consumer is entitled to rely on:

1.  :data:`~creek_mcp.api.models.CONTRACT_MODELS` is total over the module's
    live ``_WireModel`` subclasses -- checked by reflection, since every
    fixture below is keyed off the registry and so cannot check it -- and
    every model in it accepts a canonical happy payload and forbids unknown
    keys;
2.  every enum is *closed* -- membership is frozen, and the two enums that
    mirror a runtime constant (``NoteKind`` against
    ``reflect._ALLOWED_KINDS``, ``WireTierCeiling`` against
    ``policy.REMOTE_ADMITTED_CEILINGS``) are compared to that constant rather
    than to a copy of it;
3.  the wheel declares ten separate required frequency fields, in canonical
    order, with bounded ``count`` / ``share``;
4.  :class:`~creek_mcp.api.models.ErrorEnvelope` echoes nothing -- three
    fields, constant messages, and a privacy refusal reason imported from
    :mod:`creek_mcp.read_gate` rather than restated;
5.  the retry table answers #1082: a privacy refusal is ``TERMINAL``;
6.  the committed fixture bundle round-trips against ``build_bundle()``, so it
    cannot rot away from the models it documents;
7.  the ADR's published version strings equal the runtime constants;
8.  ``routed_tier`` is a constant function of the caller's own declared
    ceiling and therefore carries no bits about the content's tier;
9.  ``essay_grounded`` is required and may not be ``True`` at contract 0.2;
10. ``intimate`` is structurally unreachable in every wire position;
11. the care envelope tracks :data:`creek.care.guardrail.CARE_SIGNAL`, and the
    reflection request enforces exactly-one-of ``content`` / ``entry_ref``;
12. the layering rules hold -- ``creek/`` never imports ``creek_mcp`` (#1032),
    and ``creek_mcp/api/`` imports no web framework.

Groups 6, 7 and 12 read committed repository files on purpose. That is the
anti-rot mechanism: a bundle or an ADR that has drifted from the code is
exactly the failure these tests exist to catch, and a test that regenerated
the artifact it checks would catch nothing.
"""

from __future__ import annotations

import ast
import base64
import hashlib
import json
import re
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, get_args

import pytest
from pydantic import BaseModel, Field, RootModel, ValidationError

from creek.care.guardrail import CARE_SIGNAL
from creek.generate.indexes import CANONICAL_FREQUENCY_NAMES
from creek.models import PraxisStatus, PraxisType, PrivacyTier, ThreadStatus
from creek_mcp import policy, read_gate
from creek_mcp.api import models as api_models
from creek_mcp.api.bundle import (
    BUNDLE_DIR_NAME,
    CAPABILITIES,
    EXAMPLE_STATES,
    UNREACHABLE_CELLS,
    build_bundle,
    write_bundle,
)
from creek_mcp.api.models import (
    CONTRACT_MINOR,
    CONTRACT_MODELS,
    ERROR_MESSAGES,
    ERROR_STATUS,
    RETRY_POLICY,
    SUPPORTED_CONTRACT_MINORS,
    AgentActivityQuery,
    AgentActivityResponse,
    AgentActivityRow,
    AgentMcpDiscovery,
    CapabilitiesResponse,
    CapabilitiesStatus,
    CareEscalationResponse,
    CareResource,
    CareSignal,
    ClassificationRequest,
    ClassificationResponse,
    DriveAuthorizationExchangeRequest,
    DriveAuthorizationRequest,
    DriveAuthorizationResponse,
    DriveConnectorStatusResponse,
    DriveDisconnectResponse,
    DriveSyncResponse,
    ErrorCode,
    ErrorEnvelope,
    JobAcceptedResponse,
    JobStatusResponse,
    JournalAction,
    JournalUpsertRequest,
    JournalUpsertResponse,
    JournalWithdrawResponse,
    LetterNote,
    LetterRequest,
    LetterResponse,
    LinkRequest,
    LinkResponse,
    NotApplicableExample,
    NoteKind,
    PipelineStage,
    PipelineStageTotal,
    PipelineStatusResponse,
    PipelineTotals,
    PraxisKind,
    PraxisLifecycle,
    ReflectionNote,
    ReflectionRequest,
    ReflectionResponse,
    ReflectionStatus,
    RelatedEddy,
    RelatedPraxis,
    RelatedThread,
    RetryDisposition,
    ThreadLifecycle,
    TierModel,
    UploadAcceptedResponse,
    UploadBundleMember,
    UploadBundleMemberResult,
    UploadBundleOutcome,
    UploadBundleRequest,
    UploadBundleResponse,
    UploadIfExists,
    UploadManifestResponse,
    UploadRequest,
    UploadResponse,
    UploadStagedResponse,
    VaultState,
    VoiceDraftAttribution,
    VoiceDraftDeleteResponse,
    VoiceDraftReadResponse,
    VoiceDraftUpsertRequest,
    VoiceDraftUpsertResponse,
    WheelFrequencies,
    WheelFrequency,
    WheelResponse,
    WireTierCeiling,
)
from creek_mcp.compiled_pages import (
    MAX_RELATED_EDDIES,
    MAX_RELATED_PRAXIS,
    MAX_RELATED_THREADS,
)
from creek_mcp.contract import CONTRACT_VERSION, ONTOLOGY_VERSION
from creek_mcp.tier_ceiling import CEILING_ROUTING_TIER, routing_tier, tier_allowed
from creek_mcp.tools import reflect

if TYPE_CHECKING:
    from collections.abc import Mapping

    from creek_mcp.tier_ceiling import TierCeiling

# ---------------------------------------------------------------------------
# Repository anchors
# ---------------------------------------------------------------------------

# This file lives at ``<repo-root>/creek-tools/tests/``: parents[0] is
# ``tests``, parents[1] is ``creek-tools``, parents[2] is the repository root
# that owns ``docs/``.
REPO_ROOT = Path(__file__).resolve().parents[2]
BUNDLE_ROOT = REPO_ROOT / "docs" / "contracts" / "adepthood-v1"
ADR_PATH = (
    REPO_ROOT / "docs" / "decisions" / "2026-07-31-adepthood-http-application-api.md"
)
DECISIONS_INDEX = REPO_ROOT / "docs" / "decisions.md"

CREEK_PACKAGE = REPO_ROOT / "creek-tools" / "creek"
API_PACKAGE = REPO_ROOT / "creek-tools" / "creek_mcp" / "api"

# ---------------------------------------------------------------------------
# Canonical happy-path payloads, reused by every later group
# ---------------------------------------------------------------------------

FREQUENCY_KEYS: tuple[str, ...] = tuple(f.value for f in CANONICAL_FREQUENCY_NAMES)

ERROR_ENVELOPE_PAYLOAD: dict[str, Any] = {
    "code": "not_found",
    # Drawn from the table, never restated: the whole no-echo invariant is that
    # a message is a function of the code alone, so a fixture carrying its own
    # prose would model the thing the contract forbids.
    "message": ERROR_MESSAGES[ErrorCode.NOT_FOUND],
    "request_id": "01J0000000000000000000REQ",
}

TIER_MODEL_PAYLOAD: dict[str, Any] = {
    "ceilings": ["open", "personal"],
    "default": "open",
    "intimate_never_egresses": True,
}

VAULT_STATE_PAYLOAD: dict[str, Any] = {"available": True}

CAPABILITIES_RESPONSE_PAYLOAD: dict[str, Any] = {
    "status": "ok",
    "contract_version": CONTRACT_VERSION,
    "contract_minor": CONTRACT_MINOR,
    "supported_contract_minors": list(SUPPORTED_CONTRACT_MINORS),
    "ontology_version": ONTOLOGY_VERSION,
    "vault": VAULT_STATE_PAYLOAD,
    "tier_model": TIER_MODEL_PAYLOAD,
    "capabilities": [
        "capabilities",
        "journal-upsert",
        "reflections",
        "wheel",
        "upload",
        "drive-connector",
        "pipeline",
        "voice-drafts",
        "journal-withdraw",
        "letters",
        "agent-activity",
        "reading-recommendations",
    ],
}

JOURNAL_UPSERT_REQUEST_PAYLOAD: dict[str, Any] = {
    "content": "Woke before the alarm and walked the ridge until the fog lifted.",
    "timestamp": "2026-07-31T06:12:00Z",
    "tier": "personal",
}

JOURNAL_UPSERT_RESPONSE_PAYLOAD: dict[str, Any] = {
    "status": "ok",
    "tier_ceiling": "personal",
    "external_id": "adepthood:entry:2026-07-31T06:12:00Z",
    "fragment_id": "frag-2026-07-31-ridge-fog",
    "action": "created",
    "tier": "personal",
}

JOURNAL_WITHDRAW_RESPONSE_PAYLOAD: dict[str, Any] = {
    "status": "ok",
    "tier_ceiling": "personal",
    "action": "withdrawn",
}

UPLOAD_REQUEST_PAYLOAD: dict[str, Any] = {
    "filename": "Ridge Notes.md",
    # Derived, never a pasted literal: a hand-typed base64 blob is a fixture
    # nobody can read and nobody notices going stale.
    "content_base64": base64.b64encode(
        b"Woke before the alarm and walked the ridge.\n"
    ).decode("ascii"),
    "external_id": "adepthood:doc:2026-07-31T06:12:00Z",
    "timestamp": "2026-07-31T06:12:00Z",
    "tier": "personal",
}

UPLOAD_RESPONSE_PAYLOAD: dict[str, Any] = {
    "status": "ok",
    "tier_ceiling": "personal",
    "external_id": "adepthood:doc:2026-07-31T06:12:00Z",
    "fragment_id": "frag-2026-07-31-ridge-notes",
    "affected_fragment_ids": ["frag-2026-07-31-ridge-notes"],
    "action": "created",
    "source_type": "markdown",
}

UPLOAD_BUNDLE_MEMBER_PAYLOAD: dict[str, Any] = {
    "path": "ridge/Ridge Notes.md",
    "external_id": "adepthood:doc:2026-12-10T06:12:00Z",
}

UPLOAD_BUNDLE_REQUEST_PAYLOAD: dict[str, Any] = {
    # Schema-level only: the model never opens the ZIP, so any base64 serves.
    "content_base64": base64.b64encode(b"PK\x05\x06").decode("ascii"),
    "tier": "personal",
    "timestamp": "2026-12-10T06:12:00Z",
    "members": [UPLOAD_BUNDLE_MEMBER_PAYLOAD],
}

UPLOAD_BUNDLE_MEMBER_RESULT_PAYLOAD: dict[str, Any] = {
    "path": "ridge/Ridge Notes.md",
    "external_id": "adepthood:doc:2026-12-10T06:12:00Z",
    "outcome": "created",
    "fragment_id": "frag-2026-12-10-ridge-notes",
    "affected_fragment_ids": ["frag-2026-12-10-ridge-notes"],
}

UPLOAD_BUNDLE_RESPONSE_PAYLOAD: dict[str, Any] = {
    "status": "ok",
    "tier_ceiling": "personal",
    "members": [UPLOAD_BUNDLE_MEMBER_RESULT_PAYLOAD],
}

UPLOAD_MANIFEST_RESPONSE_PAYLOAD: dict[str, Any] = {
    "status": "manifest",
    "tier_ceiling": "personal",
    "external_id": "adepthood:doc:2026-11-20T06:12:00Z",
    "source_type": "substack",
    "manifest_posts": 3,
}

UPLOAD_STAGED_RESPONSE_PAYLOAD: dict[str, Any] = {
    "status": "staged",
    "tier_ceiling": "personal",
    "external_id": "adepthood:doc:2026-12-11T09:30:00Z",
    "job_id": "3f2b8c1e-4a5d-4e6f-8a7b-9c0d1e2f3a4b",
}

VOICE_DRAFT_ATTRIBUTION_PAYLOAD: dict[str, Any] = {
    "author": "ai",
    "author_slug": "ai-as-user",
    "voice_weight": 0.0,
}

VOICE_DRAFT_UPSERT_REQUEST_PAYLOAD: dict[str, Any] = {
    "content": "Synthetic AI-authored draft.",
    "title": "Synthetic draft",
    "tier": "personal",
}

VOICE_DRAFT_UPSERT_RESPONSE_PAYLOAD: dict[str, Any] = {
    "status": "ok",
    "tier_ceiling": "personal",
    "external_id": "adepthood-voicedraft-4ab787c21ef0",
    "fragment_id": "voice-draft-88f3a410be6c2e9a95d7d0ab",
    "action": "created",
    "tier": "personal",
    "attribution": VOICE_DRAFT_ATTRIBUTION_PAYLOAD,
}

LETTER_NOTE_PAYLOAD: dict[str, Any] = {
    "kind": "pattern",
    "anchor_text": "walked the ridge until the fog lifted",
    "note": "You keep choosing to wait for clarity.",
}

LETTER_COURSE_NOTE_PAYLOAD: dict[str, Any] = {
    "frequency": "F3",
    "phase": "bottoming_out",
    "title": "Red, bottoming out",
    "text": "What is left after the push is where the next choice begins.",
}

LETTER_PAST_NOTE_PAYLOAD: dict[str, Any] = {
    "fragment_id": "frag-river",
    "external_id": "entry-41",
}

LETTER_REQUEST_PAYLOAD: dict[str, Any] = {
    "content": "Woke before the alarm and walked the ridge until the fog lifted.",
    "note": LETTER_NOTE_PAYLOAD,
    "tier": "personal",
    "title": "Ridge letter",
    "course": [LETTER_COURSE_NOTE_PAYLOAD],
    "journal_external_id": "entry-77",
    "care": False,
}

LETTER_RESPONSE_PAYLOAD: dict[str, Any] = {
    "status": "ok",
    "tier_ceiling": "personal",
    "external_id": "adepthood-voicedraft-4ab787c21ef0",
    "fragment_id": "voice-draft-88f3a410be6c2e9a95d7d0ab",
    "action": "created",
    "tier": "personal",
    "title": "Ridge letter",
    "letter": "Synthetic letter about waiting for the fog to lift.",
    "attribution": VOICE_DRAFT_ATTRIBUTION_PAYLOAD,
    "past_notes": [LETTER_PAST_NOTE_PAYLOAD],
}

AGENT_ACTIVITY_QUERY_PAYLOAD: dict[str, Any] = {
    "limit": 20,
    "since": "2026-10-24T00:00:00Z",
}

AGENT_ACTIVITY_ROW_PAYLOAD: dict[str, Any] = {
    "consumer": "acct_91",
    "tool": "creek.draft",
    "at": "2026-10-24T18:02:11Z",
    "outcome": "admitted",
}

AGENT_ACTIVITY_RESPONSE_PAYLOAD: dict[str, Any] = {
    "status": "ok",
    "tier_ceiling": "open",
    "skipped": 0,
    "rows": [AGENT_ACTIVITY_ROW_PAYLOAD],
}

EXPORT_DOCUMENT_PAYLOAD: dict[str, Any] = {
    "document_id": "adepthood-doc-example-0a1b2c3d4e5f.txt",
    "size_bytes": 4,
    "sha256": "0" * 64,
    "content_base64": "AAAAAA==",
    "content_included": True,
}

EXPORT_FRAGMENT_PAYLOAD: dict[str, Any] = {
    "fragment_id": "frag-example-0001",
    "tier": "personal",
    "frequency": "F3",
    "phase": "rising",
    "source_platform": "document",
    "document_id": "adepthood-doc-example-0a1b2c3d4e5f.txt",
    "markdown": "---\ntype: fragment\n---\nSynthetic.\n",
    "content_included": True,
}

EXPORT_RESPONSE_PAYLOAD: dict[str, Any] = {
    "status": "ok",
    "documents": [EXPORT_DOCUMENT_PAYLOAD],
    "fragments": [EXPORT_FRAGMENT_PAYLOAD],
    "skipped": 0,
    "next_cursor": "f-" + "a" * 64,
}

VOICE_DRAFT_READ_RESPONSE_PAYLOAD: dict[str, Any] = {
    "status": "ok",
    "tier_ceiling": "personal",
    "external_id": "adepthood-voicedraft-4ab787c21ef0",
    "fragment_id": "voice-draft-88f3a410be6c2e9a95d7d0ab",
    "title": "Synthetic draft",
    "content": "Synthetic AI-authored draft.",
    "tier": "personal",
    "attribution": VOICE_DRAFT_ATTRIBUTION_PAYLOAD,
}

VOICE_DRAFT_DELETE_RESPONSE_PAYLOAD: dict[str, Any] = {
    "status": "ok",
    "tier_ceiling": "personal",
    "external_id": "adepthood-voicedraft-4ab787c21ef0",
    "action": "deleted",
}

DRIVE_STATUS_RESPONSE_PAYLOAD: dict[str, Any] = {
    "status": "ok",
    "tier_ceiling": "open",
    "connection": "connected",
    "scopes": ["https://www.googleapis.com/auth/drive.readonly"],
    "can_sync": True,
}

DRIVE_AUTHORIZATION_REQUEST_PAYLOAD: dict[str, Any] = {
    "redirect_uri": "https://adepthood.example/connectors/drive/return",
}

DRIVE_AUTHORIZATION_RESPONSE_PAYLOAD: dict[str, Any] = {
    "status": "ok",
    "tier_ceiling": "open",
    "authorization_url": (
        "https://accounts.google.com/o/oauth2/auth?response_type=code"
        "&client_id=example.apps.googleusercontent.com"
        "&scope=https%3A%2F%2Fwww.googleapis.com%2Fauth%2Fdrive.readonly"
        "&state=synthetic-example-state"
    ),
    "state": "synthetic-example-state",
}

DRIVE_AUTHORIZATION_EXCHANGE_REQUEST_PAYLOAD: dict[str, Any] = {
    "code": "synthetic-example-authorization-code",
}

DRIVE_SYNC_RESPONSE_PAYLOAD: dict[str, Any] = {
    "status": "ok",
    "tier_ceiling": "open",
    "files_fetched": 3,
    "files_unchanged": 11,
    "files_failed": 0,
    "files_unsupported": 1,
    "fragments_failed": 0,
    "fragments_created": 2,
    "fragments_updated": 1,
    "fragments_unchanged": 0,
}

CLASSIFICATION_REQUEST_PAYLOAD: dict[str, Any] = {
    "method": "llm",
    "retier": False,
}

CLASSIFICATION_RESPONSE_PAYLOAD: dict[str, Any] = {
    "status": "ok",
    "tier_ceiling": "personal",
    "method": "llm",
    "total": 12,
    "classified": 10,
    "preserved_manual": 2,
    "preserved_llm": 0,
    "privacy_tiers_assigned": 0,
    "retiered": 0,
    "praxis_marked": 0,
    "tags_extracted": 5,
    "complete": True,
}

LINK_REQUEST_PAYLOAD: dict[str, Any] = {"method": "eddies"}

LINK_RESPONSE_PAYLOAD: dict[str, Any] = {
    "status": "ok",
    "tier_ceiling": "personal",
    "method": "eddies",
    "fragment_count": 12,
    "link_count": 9,
    "largest_cluster_fragments": 0,
    "clusters_split": 0,
    "oversized_discarded": 0,
}

JOB_ACCEPTED_RESPONSE_PAYLOAD: dict[str, Any] = {
    "status": "accepted",
    "job_id": "00000000-0000-4000-8000-000000000000",
    "state": "queued",
}

JOB_STATUS_RESPONSE_PAYLOAD: dict[str, Any] = {
    "status": "ok",
    "job_id": "00000000-0000-4000-8000-000000000000",
    "state": "succeeded",
    "result": CLASSIFICATION_RESPONSE_PAYLOAD,
}

DRIVE_DISCONNECT_RESPONSE_PAYLOAD: dict[str, Any] = {
    "status": "ok",
    "tier_ceiling": "open",
    "connection": "not_connected",
    "remote_revoked": True,
}

REFLECTION_REQUEST_PAYLOAD: dict[str, Any] = {
    "content": "I keep saying yes to things I do not want.",
    "max_notes": 3,
}

REFLECTION_NOTE_PAYLOAD: dict[str, Any] = {
    "quote": "I keep saying yes",
    "kind": "pattern",
    "note": "The same yes turns up whenever the room goes quiet.",
}

CARE_RESOURCE_PAYLOAD: dict[str, Any] = {
    "name": "988 Suicide & Crisis Lifeline (US)",
    "contact": "Call or text 988",
}

RELATED_PRAXIS_PAYLOAD: dict[str, Any] = {
    "title": "Rest before the collapse",
    "praxis_type": "practice",
    "status": "active",
    "excerpt": "Synthetic example prose.",
}

RELATED_EDDY_PAYLOAD: dict[str, Any] = {
    "title": "Rest and Ruin",
    "description": "Synthetic example description.",
    "fragment_count": 12,
    "formed": "2026-03-04",
}

RELATED_THREAD_PAYLOAD: dict[str, Any] = {
    "id": "thread-0000000001",
    "title": "Leaving the firm",
    "status": "active",
}

REFLECTION_RESPONSE_PAYLOAD: dict[str, Any] = {
    "status": "ok",
    "tier_ceiling": "personal",
    "routed_tier": "personal",
    "notes": [REFLECTION_NOTE_PAYLOAD],
    "essay": None,
    "essay_grounded": False,
}

CARE_ESCALATION_RESPONSE_PAYLOAD: dict[str, Any] = {
    "status": "escalate",
    "tier_ceiling": "personal",
    "reason": "acute_distress",
    "care_signal": CARE_SIGNAL,
}

WHEEL_FREQUENCY_PAYLOAD: dict[str, Any] = {
    "name": "Agency",
    "count": 4,
    "share": 0.4,
}

WHEEL_FREQUENCIES_PAYLOAD: dict[str, Any] = {
    frequency.value: {"name": name, "count": 1, "share": 0.1}
    for frequency, name in CANONICAL_FREQUENCY_NAMES.items()
}

EMPTY_WHEEL_FREQUENCIES_PAYLOAD: dict[str, Any] = {
    frequency.value: {"name": name, "count": 0, "share": 0.0}
    for frequency, name in CANONICAL_FREQUENCY_NAMES.items()
}

WHEEL_RESPONSE_PAYLOAD: dict[str, Any] = {
    "status": "ok",
    "tier_ceiling": "open",
    "total_classified": 10,
    "unclassified": 0,
    "wheel": WHEEL_FREQUENCIES_PAYLOAD,
}

NOT_APPLICABLE_EXAMPLE_PAYLOAD: dict[str, Any] = {
    "unreachable": True,
    "reason": (
        "the acute-distress guard runs only on the reflection and letter "
        "paths, so this capability has no care-escalation response shape"
    ),
}

# Keyed by ``__name__`` rather than by a literal, so the table cannot drift
# from the classes it describes and every imported model is genuinely used.
_READING = {
    "content_id": 24,
    "title": "A synthetic reading",
    "content": "Notice physical sensations.",
}
_READING_SOURCE = {
    "entry_id": 8,
    "tier": "personal",
    "content": "I noticed tension in my shoulders.",
}
_RECOMMENDATION = {
    "content_id": 24,
    "entry_id": 8,
    "quote": "tension in my shoulders",
    "reason": "You describe bodily tension.",
    "benefit": "An attention practice.",
}

_PIPELINE_STAGE_PAYLOAD: dict[str, Any] = {
    "stage": "classified",
    "at": "2026-11-20T17:03:40Z",
    "outcome": "ok",
}
_PIPELINE_FOLDER_PAYLOAD: dict[str, Any] = {
    "path": "01-Fragments/Writing/Substack",
    "count": 3,
    "last_written_at": "2026-11-20T17:02:11Z",
    "writer": "ingest",
    "writer_reason": None,
}
_PIPELINE_DOCUMENT_PAYLOAD: dict[str, Any] = {
    "external_id": "adepthood:upload:1",
    "filename": "on-attention.html",
    "fragment_path": "01-Fragments/Writing/Substack/on-attention.md",
    "fragment_count": 1,
    "stages": [
        {"stage": "ingested", "at": "2026-11-20T17:02:11Z", "outcome": "ok"},
        _PIPELINE_STAGE_PAYLOAD,
    ],
}
_PIPELINE_JOB_PAYLOAD: dict[str, Any] = {
    "job_id": "00000000-0000-4000-8000-000000000001",
    "kind": "link",
    "method": "embeddings",
    "state": "running",
    "failure_code": None,
    "updated_at": "2026-11-20T17:05:30Z",
}

_PIPELINE_STAGE_TOTAL_PAYLOAD: dict[str, Any] = {
    "stage": "classified",
    "covered": 1180,
    "partial": 60,
    "failed": 0,
}

_PIPELINE_TOTALS_PAYLOAD: dict[str, Any] = {
    "documents": 1240,
    "stages": [
        {"stage": stage.value, "covered": 0, "partial": 0, "failed": 0}
        | ({"covered": 1240} if stage is PipelineStage.INGESTED else {})
        for stage in PipelineStage
    ],
}

_ACCESS_LOG_ROW_PAYLOAD: Final[dict[str, Any]] = {
    "seq": 1,
    "at": "2026-11-30T09:14:03Z",
    "consumer": "adepthood",
    "tool": "creek.reflect",
    "outcome": "admitted",
    "returns_content": True,
    "on_behalf_of": "s_7f3a9c",
    "prev": "0" * 64,
}

_STAND_IN_COUNT_PAYLOAD: Final[dict[str, Any]] = {
    "category": "praxis-pages",
    "cleared": 9,
    "unverified": 1,
}
_PRAXIS_SOURCE_PAYLOAD: Final[dict[str, Any]] = {
    "fragment_id": "frag-abc",
    "title": "Morning sit",
    "external_id": "entry-42",
}
_PRAXIS_SUMMARY_PAYLOAD: Final[dict[str, Any]] = {
    "praxis_id": "praxis-frag-abc",
    "cadence": "Daily",
    "praxis_type": "habit",
    "status": "proposed",
    "title": "Sit each morning.",
    "excerpt": "Praxis `Sit each morning.` is a habit (proposed).",
    "sources": [_PRAXIS_SOURCE_PAYLOAD],
    "derivation": {"potential": "model", "cadence": "model"},
}
_PRAXIS_LIST_PAYLOAD: Final[dict[str, Any]] = {
    "status": "ok",
    "tier_ceiling": "personal",
    "pages": [_PRAXIS_SUMMARY_PAYLOAD],
    "keyword_derived": 0,
}

_COMPLETION_CANDIDATE: Final[dict[str, Any]] = {
    "index": 4,
    "name": "Drink water",
    "kind": "habit",
    "unit": "oz",
}
_COMPLETION_HIT: Final[dict[str, Any]] = {
    "index": 4,
    "quote": "drank 64 oz of water",
    "amount": 64.0,
    "unit": "oz",
    "when": "yesterday",
}

HAPPY_PAYLOADS: dict[str, dict[str, Any]] = {
    "CompletionCandidate": _COMPLETION_CANDIDATE,
    "CompletionHit": _COMPLETION_HIT,
    "CompletionCheckRequest": {
        "content": "I drank 64 oz of water yesterday.",
        "tier": "personal",
        "candidates": [_COMPLETION_CANDIDATE],
    },
    "CompletionCheckResponse": {"status": "checked", "hits": [_COMPLETION_HIT]},
    "ReadingCandidate": _READING,
    "ReadingSource": _READING_SOURCE,
    "ReadingRecommendation": _RECOMMENDATION,
    "ReadingRecommendationRequest": {
        "catalog_version": "course-1",
        "readings": [_READING],
        "sources": [_READING_SOURCE],
    },
    "ReadingRecommendationResponse": {
        "status": "ok",
        "recommendation": _RECOMMENDATION,
    },
    AgentActivityQuery.__name__: AGENT_ACTIVITY_QUERY_PAYLOAD,
    AgentActivityResponse.__name__: AGENT_ACTIVITY_RESPONSE_PAYLOAD,
    AgentActivityRow.__name__: AGENT_ACTIVITY_ROW_PAYLOAD,
    AgentMcpDiscovery.__name__: {
        "resource": "https://v-7q2k.creek.example/mcp",
        "authorization_server": "https://api.adepthood.example",
    },
    CapabilitiesResponse.__name__: CAPABILITIES_RESPONSE_PAYLOAD,
    CareEscalationResponse.__name__: CARE_ESCALATION_RESPONSE_PAYLOAD,
    CareResource.__name__: CARE_RESOURCE_PAYLOAD,
    CareSignal.__name__: CARE_SIGNAL,
    ClassificationRequest.__name__: CLASSIFICATION_REQUEST_PAYLOAD,
    ClassificationResponse.__name__: CLASSIFICATION_RESPONSE_PAYLOAD,
    DriveAuthorizationExchangeRequest.__name__: (
        DRIVE_AUTHORIZATION_EXCHANGE_REQUEST_PAYLOAD
    ),
    DriveAuthorizationRequest.__name__: DRIVE_AUTHORIZATION_REQUEST_PAYLOAD,
    DriveAuthorizationResponse.__name__: DRIVE_AUTHORIZATION_RESPONSE_PAYLOAD,
    DriveConnectorStatusResponse.__name__: DRIVE_STATUS_RESPONSE_PAYLOAD,
    DriveDisconnectResponse.__name__: DRIVE_DISCONNECT_RESPONSE_PAYLOAD,
    DriveSyncResponse.__name__: DRIVE_SYNC_RESPONSE_PAYLOAD,
    ErrorEnvelope.__name__: ERROR_ENVELOPE_PAYLOAD,
    "ExportDocument": EXPORT_DOCUMENT_PAYLOAD,
    "ExportFragment": EXPORT_FRAGMENT_PAYLOAD,
    "ExportQuery": {"cursor": "d-" + "0" * 64, "limit": 50},
    "JournalWithdrawQuery": {"revision": 7},
    "ExportResponse": EXPORT_RESPONSE_PAYLOAD,
    "VoiceProfilesResponse": {
        "status": "ok",
        "tier_ceiling": "personal",
        "profiles": 4,
        "samples_written": 37,
        "samples_removed": 2,
    },
    "PraxisListResponse": _PRAXIS_LIST_PAYLOAD,
    "PraxisPageResponse": {
        "status": "ok",
        "tier_ceiling": "personal",
        "page": _PRAXIS_SUMMARY_PAYLOAD,
        "markdown": "Praxis `Sit each morning.` is a habit (proposed).",
    },
    "PraxisSourceRef": _PRAXIS_SOURCE_PAYLOAD,
    "PraxisSummary": _PRAXIS_SUMMARY_PAYLOAD,
    "PraxisWireDerivation": {"potential": "model", "cadence": "keyword"},
    "AccessLogHead": {"seq": 1, "hash": "a" * 64},
    "AccessLogQuery": {"after": 0, "limit": 100},
    "AccessLogResponse": {
        "status": "ok",
        "rows": [_ACCESS_LOG_ROW_PAYLOAD],
        "head": {"seq": 1, "hash": "a" * 64},
    },
    "AccessLogRow": _ACCESS_LOG_ROW_PAYLOAD,
    "StandInCategoryCount": _STAND_IN_COUNT_PAYLOAD,
    "StandInResetRequest": {"dry_run": True},
    "StandInResetResponse": {
        "status": "ok",
        "dry_run": True,
        "categories": [_STAND_IN_COUNT_PAYLOAD],
    },
    "PipelineDocumentStatus": _PIPELINE_DOCUMENT_PAYLOAD,
    "PipelineFolderStatus": _PIPELINE_FOLDER_PAYLOAD,
    "PipelineJobSummary": _PIPELINE_JOB_PAYLOAD,
    "PipelineStageRecord": _PIPELINE_STAGE_PAYLOAD,
    "PipelineStageTotal": _PIPELINE_STAGE_TOTAL_PAYLOAD,
    "PipelineStatusQuery": {"limit": 50},
    "PipelineStatusResponse": {
        "status": "ok",
        "tier_ceiling": "personal",
        "folders": [
            _PIPELINE_FOLDER_PAYLOAD,
            {
                "path": "09-Reference/External-Sources",
                "count": 0,
                "last_written_at": None,
                "writer": None,
                "writer_reason": "owner_curated",
            },
        ],
        "documents": [_PIPELINE_DOCUMENT_PAYLOAD],
        "documents_withheld": 0,
        "jobs": [_PIPELINE_JOB_PAYLOAD],
        "totals": _PIPELINE_TOTALS_PAYLOAD,
    },
    "PipelineTotals": _PIPELINE_TOTALS_PAYLOAD,
    JournalUpsertRequest.__name__: JOURNAL_UPSERT_REQUEST_PAYLOAD,
    JournalUpsertResponse.__name__: JOURNAL_UPSERT_RESPONSE_PAYLOAD,
    JournalWithdrawResponse.__name__: JOURNAL_WITHDRAW_RESPONSE_PAYLOAD,
    "LetterCourseNote": LETTER_COURSE_NOTE_PAYLOAD,
    LetterNote.__name__: LETTER_NOTE_PAYLOAD,
    "LetterPastNote": LETTER_PAST_NOTE_PAYLOAD,
    LetterRequest.__name__: LETTER_REQUEST_PAYLOAD,
    LetterResponse.__name__: LETTER_RESPONSE_PAYLOAD,
    JobAcceptedResponse.__name__: JOB_ACCEPTED_RESPONSE_PAYLOAD,
    JobStatusResponse.__name__: JOB_STATUS_RESPONSE_PAYLOAD,
    LinkRequest.__name__: LINK_REQUEST_PAYLOAD,
    LinkResponse.__name__: LINK_RESPONSE_PAYLOAD,
    NotApplicableExample.__name__: NOT_APPLICABLE_EXAMPLE_PAYLOAD,
    "PastNoteReference": {
        "fragment_id": "frag-river",
        "external_id": None,
        "title": "A quiet week",
        "written_on": "2026-03-04",
        "relation": "same_place",
        "quote": "The world kept its shape without me.",
    },
    ReflectionNote.__name__: REFLECTION_NOTE_PAYLOAD,
    ReflectionRequest.__name__: REFLECTION_REQUEST_PAYLOAD,
    ReflectionResponse.__name__: REFLECTION_RESPONSE_PAYLOAD,
    RelatedEddy.__name__: RELATED_EDDY_PAYLOAD,
    RelatedThread.__name__: RELATED_THREAD_PAYLOAD,
    RelatedPraxis.__name__: RELATED_PRAXIS_PAYLOAD,
    TierModel.__name__: TIER_MODEL_PAYLOAD,
    UploadBundleMember.__name__: UPLOAD_BUNDLE_MEMBER_PAYLOAD,
    UploadBundleMemberResult.__name__: UPLOAD_BUNDLE_MEMBER_RESULT_PAYLOAD,
    UploadBundleRequest.__name__: UPLOAD_BUNDLE_REQUEST_PAYLOAD,
    UploadBundleResponse.__name__: UPLOAD_BUNDLE_RESPONSE_PAYLOAD,
    UploadManifestResponse.__name__: UPLOAD_MANIFEST_RESPONSE_PAYLOAD,
    UploadRequest.__name__: UPLOAD_REQUEST_PAYLOAD,
    UploadResponse.__name__: UPLOAD_RESPONSE_PAYLOAD,
    UploadStagedResponse.__name__: UPLOAD_STAGED_RESPONSE_PAYLOAD,
    UploadAcceptedResponse.__name__: UPLOAD_STAGED_RESPONSE_PAYLOAD,
    VaultState.__name__: VAULT_STATE_PAYLOAD,
    VoiceDraftAttribution.__name__: VOICE_DRAFT_ATTRIBUTION_PAYLOAD,
    VoiceDraftDeleteResponse.__name__: VOICE_DRAFT_DELETE_RESPONSE_PAYLOAD,
    VoiceDraftReadResponse.__name__: VOICE_DRAFT_READ_RESPONSE_PAYLOAD,
    VoiceDraftUpsertRequest.__name__: VOICE_DRAFT_UPSERT_REQUEST_PAYLOAD,
    VoiceDraftUpsertResponse.__name__: VOICE_DRAFT_UPSERT_RESPONSE_PAYLOAD,
    WheelFrequencies.__name__: WHEEL_FREQUENCIES_PAYLOAD,
    WheelFrequency.__name__: WHEEL_FREQUENCY_PAYLOAD,
    WheelResponse.__name__: WHEEL_RESPONSE_PAYLOAD,
}

MODEL_NAMES: tuple[str, ...] = tuple(sorted(HAPPY_PAYLOADS))

# ---------------------------------------------------------------------------
# Frozen enum / table expectations
# ---------------------------------------------------------------------------

EXPECTED_ERROR_CODES: frozenset[str] = frozenset(
    {
        "unauthenticated",
        "invalid_request",
        "incompatible_version",
        "privacy_refused",
        "not_found",
        "unsupported_capability",
        "unsupported_source",
        "unavailable",
        "temporarily_unavailable",
        "rate_limited",
        "request_key_rejected",
        "inference_unavailable",
        "stale_revision",
        "document_exists",
        "internal_error",
    }
)

EXPECTED_ERROR_STATUS: tuple[tuple[str, int], ...] = (
    ("unauthenticated", 401),
    ("invalid_request", 422),
    ("incompatible_version", 409),
    ("privacy_refused", 403),
    ("not_found", 404),
    ("unsupported_capability", 501),
    ("unsupported_source", 415),
    ("unavailable", 503),
    ("temporarily_unavailable", 503),
    ("rate_limited", 429),
    ("request_key_rejected", 424),
    ("inference_unavailable", 503),
    ("stale_revision", 409),
    ("document_exists", 409),
    ("internal_error", 500),
)

ALLOWED_HTTP_STATUSES: frozenset[int] = frozenset(
    {401, 403, 404, 409, 415, 422, 424, 429, 500, 501, 503}
)

EXPECTED_RETRY_POLICY: tuple[tuple[str, str], ...] = (
    ("unauthenticated", "terminal"),
    ("invalid_request", "terminal"),
    ("incompatible_version", "terminal"),
    ("privacy_refused", "terminal"),
    ("not_found", "terminal"),
    ("unsupported_capability", "terminal"),
    ("unsupported_source", "terminal"),
    ("unavailable", "retry_after_operator_action"),
    ("temporarily_unavailable", "retry_with_backoff"),
    ("rate_limited", "retry_with_backoff"),
    ("request_key_rejected", "terminal"),
    ("inference_unavailable", "retry_after_operator_action"),
    ("stale_revision", "terminal"),
    ("document_exists", "terminal"),
    ("internal_error", "retry_with_backoff"),
)

ERROR_TABLES: Mapping[str, Mapping[ErrorCode, object]] = {
    "ERROR_STATUS": ERROR_STATUS,
    "ERROR_MESSAGES": ERROR_MESSAGES,
    "RETRY_POLICY": RETRY_POLICY,
}

# Request-shaped keys a debug-minded implementer is most likely to bolt onto
# an error response. Every one of them would echo caller material -- or, worse,
# resolved vault material -- back out over the wire.
ECHO_KEYS: tuple[str, ...] = (
    "input",
    "detail",
    "received",
    "body",
    "content",
    "entry_ref",
    "tier",
)

EXPECTED_UNREACHABLE_CELLS: frozenset[tuple[str, str]] = frozenset(
    {
        ("capabilities", "care-escalation"),
        ("journal-upsert", "care-escalation"),
        ("wheel", "care-escalation"),
        ("upload", "care-escalation"),
        ("drive-connector", "care-escalation"),
        ("pipeline", "care-escalation"),
        ("voice-drafts", "care-escalation"),
        ("journal-withdraw", "care-escalation"),
        ("journal-withdraw", "refusal"),
        ("agent-activity", "care-escalation"),
        ("reading-recommendations", "care-escalation"),
        ("agent-activity", "refusal"),
        ("export", "care-escalation"),
        ("voice-profiles", "care-escalation"),
        ("praxis", "care-escalation"),
        ("stand-in-reset", "care-escalation"),
        ("access-log", "care-escalation"),
        ("upload-bundle", "care-escalation"),
        ("completion-checks", "care-escalation"),
    }
)

FORBIDDEN_API_IMPORTS: frozenset[str] = frozenset(
    {"fastapi", "starlette", "uvicorn", "httpx"}
)

CREEK_SOURCES: tuple[str, ...] = tuple(
    path.relative_to(REPO_ROOT).as_posix()
    for path in sorted(CREEK_PACKAGE.rglob("*.py"))
)

ADR_CONTRACT_VERSION_PATTERN = r"- \*\*Contract version\*\*: `(?P<v>[^`]+)`"
ADR_ONTOLOGY_VERSION_PATTERN = r"- \*\*Ontology version\*\*: `(?P<v>[^`]+)`"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _matrix() -> tuple[tuple[str, str], ...]:
    """Return every ``(capability, state)`` cell of the fixture matrix."""
    return tuple(
        (capability, state) for capability in CAPABILITIES for state in EXAMPLE_STATES
    )


def _example_path(capability: str, state: str) -> Path:
    """Return the committed fixture path for one matrix cell."""
    return BUNDLE_ROOT / "examples" / capability / f"{state}.json"


def _load_manifest() -> dict[str, Any]:
    """Return the committed bundle manifest, parsed."""
    parsed: dict[str, Any] = json.loads(
        (BUNDLE_ROOT / "manifest.json").read_text(encoding="utf-8"),
    )
    return parsed


def _manifest_entries() -> list[dict[str, Any]]:
    """Return every file entry recorded in the bundle manifest."""
    entries: list[dict[str, Any]] = _load_manifest()["files"]
    return entries


def _example_entries() -> list[dict[str, Any]]:
    """Return the manifest entries that describe example fixtures."""
    return [entry for entry in _manifest_entries() if entry["capability"] is not None]


def _files_on_disk() -> dict[str, str]:
    """Return every committed bundle file as ``relative posix path -> text``."""
    return {
        path.relative_to(BUNDLE_ROOT).as_posix(): path.read_text(encoding="utf-8")
        for path in sorted(BUNDLE_ROOT.rglob("*"))
        if path.is_file()
    }


def _imported_roots(source: str) -> set[str]:
    """Return the top-level module names *source* imports, by AST alone."""
    tree = ast.parse(source)
    roots = {
        alias.name.split(".")[0]
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        for alias in node.names
    }
    roots.update(
        node.module.split(".")[0]
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module is not None
    )
    return roots


def _api_sources() -> list[Path]:
    """Return every Python source under ``creek_mcp/api/``, sorted."""
    if not API_PACKAGE.is_dir():
        return []
    return sorted(API_PACKAGE.rglob("*.py"))


def _wire_model_subclasses(
    namespace: Mapping[str, object],
) -> dict[str, type[BaseModel]]:
    """Return every published wire model in *namespace*, keyed by class name.

    Discovery walks the live objects in the namespace rather than
    :data:`CONTRACT_MODELS`, which is the whole point: every other fixture in
    this module (``HAPPY_PAYLOADS``, ``MODEL_NAMES``) is keyed off the registry,
    so the registry cannot be checked for completeness against itself.

    The base class is excluded by identity, not by a name convention, and no
    module filter is applied -- a wire model defined elsewhere and merely
    imported into :mod:`creek_mcp.api.models` still has to be registered.

    A :class:`~pydantic.RootModel` subclass counts too: it is how one status
    publishes two bodies told apart by a discriminator (#2129's
    ``UploadAcceptedResponse``), and it is as invisible to the bundle as any
    other model when it is left out of the registry.
    """
    bases = (api_models._WireModel, RootModel)
    return {
        obj.__name__: obj
        for obj in namespace.values()
        if isinstance(obj, type) and issubclass(obj, bases) and obj not in bases
    }


def _closed(model: type[BaseModel]) -> bool:
    """Return whether *model* forbids extra keys; a root union, through each member.

    A :class:`~pydantic.RootModel` cannot carry ``extra`` itself, so it is closed
    exactly when every model its root may be is closed.
    """
    if issubclass(model, RootModel):
        root = model.model_fields["root"].annotation
        members = [arg for arg in get_args(root) if isinstance(arg, type)]
        return bool(members) and all(_closed(member) for member in members)
    return model.model_config.get("extra") == "forbid"


def _admitted_ceiling_tier_pairs() -> tuple[tuple[TierCeiling, PrivacyTier], ...]:
    """Return every ``(remote ceiling, admitted tier)`` pair ``/v1`` can see."""
    return tuple(
        (ceiling, tier)
        for ceiling in sorted(policy.REMOTE_ADMITTED_CEILINGS)
        for tier in PrivacyTier
        if tier_allowed(tier, ceiling)
    )


# ---------------------------------------------------------------------------
# Group 1 -- happy path
# ---------------------------------------------------------------------------


def test_every_wire_model_subclass_is_registered_in_contract_models() -> None:
    """``CONTRACT_MODELS`` is total over the module's live ``_WireModel`` tree.

    A model defined in :mod:`creek_mcp.api.models` but forgotten in the registry
    would be invisible to every other test here -- they key their fixtures off
    ``CONTRACT_MODELS`` itself -- and, because :mod:`creek_mcp.api.bundle` walks
    the same mapping to emit ``schemas/<name>.schema.json``, it would also be
    absent from the published bundle without a single check going red. This is
    the one assertion that reads the module's class list instead of the
    registry, and it is an equality so it catches the reverse too: a registry
    entry whose class no longer lives in the module.
    """
    assert _wire_model_subclasses(vars(api_models)) == CONTRACT_MODELS


def test_wire_model_registry_check_catches_an_unregistered_subclass() -> None:
    """The completeness check above is not vacuous.

    Reflection-based guards fail open when the discovery predicate stops
    matching -- the sweep finds nothing, the equality holds, and the test stays
    green while the invariant rots. So this pins the negative case: a
    ``_WireModel`` subclass that nobody added to ``CONTRACT_MODELS`` is
    discovered, and the equality that
    ``test_every_wire_model_subclass_is_registered_in_contract_models`` asserts
    is exactly what breaks.
    """

    class ForgottenModel(api_models._WireModel):
        """A wire model whose author forgot the ``CONTRACT_MODELS`` entry."""

        value: str = Field(description="Filler field; the omission is the point.")

    namespace = {**vars(api_models), ForgottenModel.__name__: ForgottenModel}
    discovered = _wire_model_subclasses(namespace)

    assert discovered == {**CONTRACT_MODELS, ForgottenModel.__name__: ForgottenModel}
    assert discovered != CONTRACT_MODELS


def test_happy_payloads_cover_every_contract_model() -> None:
    """The happy-path payload table is total over ``CONTRACT_MODELS``."""
    assert set(HAPPY_PAYLOADS) == set(CONTRACT_MODELS)


def test_contract_models_are_keyed_by_class_name() -> None:
    """``CONTRACT_MODELS`` keys are the class names the manifest references."""
    actual = {name: cls.__name__ for name, cls in CONTRACT_MODELS.items()}
    assert actual == {name: name for name in CONTRACT_MODELS}


@pytest.mark.parametrize("model_name", MODEL_NAMES)
def test_contract_model_is_a_pydantic_model(model_name: str) -> None:
    """Every contract entry is a Pydantic ``BaseModel`` subclass."""
    assert issubclass(CONTRACT_MODELS[model_name], BaseModel)


@pytest.mark.parametrize("model_name", MODEL_NAMES)
def test_contract_model_validates_its_happy_payload(model_name: str) -> None:
    """Each contract model accepts its canonical well-formed payload."""
    model = CONTRACT_MODELS[model_name]
    instance = model.model_validate(HAPPY_PAYLOADS[model_name])
    assert isinstance(instance, model)


@pytest.mark.parametrize("model_name", MODEL_NAMES)
def test_contract_model_forbids_extra_fields(model_name: str) -> None:
    """Every contract model is closed: ``extra="forbid"``, no passthrough."""
    assert _closed(CONTRACT_MODELS[model_name])


@pytest.mark.parametrize("model_name", MODEL_NAMES)
def test_contract_model_rejects_an_unknown_key(model_name: str) -> None:
    """An unknown key is a hard validation error, not a tolerated addition."""
    payload = {**HAPPY_PAYLOADS[model_name], "smuggled_field": "surprise"}
    with pytest.raises(ValidationError):
        CONTRACT_MODELS[model_name].model_validate(payload)


# ---------------------------------------------------------------------------
# Group 2 -- closed enums
# ---------------------------------------------------------------------------


def test_error_code_membership_is_frozen() -> None:
    """``ErrorCode`` carries exactly the fifteen agreed wire codes.

    Nine since contract 0.2; ``unsupported_source`` joined at 0.8 (#1524),
    which is also what brought ``415`` into the published status set,
    ``rate_limited`` joined at 0.19 (#1894, ADR-0016), which brought ``429``,
    ``request_key_rejected`` joined at 0.28 (ADR-0015), which brought
    ``424``, and ``inference_unavailable`` joined at 0.41 (#2152) as a third
    ``503``, so it brought no status, ``stale_revision`` joined at 0.52
    (#2233) as a second ``409``, so it brought none either, and
    ``document_exists`` joined at 0.57 (#2308) as a third ``409``.
    """
    assert {code.value for code in ErrorCode} == EXPECTED_ERROR_CODES
    assert len(ErrorCode) == 15


def test_error_code_has_no_care_escalation_member() -> None:
    """Care escalation is a 200-shaped success, so it is never an error code."""
    assert "care_escalation" not in {code.value for code in ErrorCode}


def test_note_kind_mirrors_the_reflect_tool_allowed_kinds() -> None:
    """``NoteKind`` tracks ``reflect._ALLOWED_KINDS`` instead of copying it."""
    assert set(NoteKind) == {NoteKind(kind) for kind in reflect._ALLOWED_KINDS}
    assert {kind.value for kind in NoteKind} == reflect._ALLOWED_KINDS
    assert len(NoteKind) == 7


def test_wire_tier_ceiling_matches_the_remote_admitted_ceilings() -> None:
    """``/v1`` is remote by construction, so its ceilings are the remote cap."""
    remote = {ceiling.value for ceiling in policy.REMOTE_ADMITTED_CEILINGS}
    assert {ceiling.value for ceiling in WireTierCeiling} == remote


@pytest.mark.parametrize("value", ["intimate", "all"])
def test_wire_tier_ceiling_rejects_non_remote_values(value: str) -> None:
    """``intimate`` / ``all`` are not constructible on the wire at all."""
    with pytest.raises(ValueError, match=value):
        WireTierCeiling(value)


@pytest.mark.parametrize(
    ("enum_cls", "expected_values"),
    [
        (WireTierCeiling, {"open", "personal"}),
        (CapabilitiesStatus, {"ok", "uninitialized", "incompatible"}),
        (JournalAction, {"created", "updated", "unchanged"}),
        (ReflectionStatus, {"ok", "empty", "escalate"}),
        (
            RetryDisposition,
            {"terminal", "retry_after_operator_action", "retry_with_backoff"},
        ),
        (
            PraxisKind,
            {"commitment", "framework", "habit", "insight", "practice"},
        ),
        (PraxisLifecycle, {"active", "integrated", "proposed", "released"}),
        (ThreadLifecycle, {"active", "dormant", "resolved"}),
        (UploadIfExists, {"replace", "refuse"}),
        (
            UploadBundleOutcome,
            {"created", "updated", "unchanged", "refused", "deferred"},
        ),
    ],
    ids=[
        "WireTierCeiling",
        "CapabilitiesStatus",
        "JournalAction",
        "ReflectionStatus",
        "RetryDisposition",
        "PraxisKind",
        "PraxisLifecycle",
        "ThreadLifecycle",
        "UploadIfExists",
        "UploadBundleOutcome",
    ],
)
def test_enum_membership_is_pinned(
    enum_cls: type[StrEnum], expected_values: set[str]
) -> None:
    """Each wire enum is a closed ``StrEnum`` with exactly the agreed members."""
    assert issubclass(enum_cls, StrEnum)
    assert {member.value for member in enum_cls} == expected_values


# ---------------------------------------------------------------------------
# Group 3 -- the wheel
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("key", FREQUENCY_KEYS)
def test_wheel_frequencies_requires_every_frequency(key: str) -> None:
    """All ten frequencies are required; a missing one is a validation error."""
    payload = {k: v for k, v in WHEEL_FREQUENCIES_PAYLOAD.items() if k != key}
    with pytest.raises(ValidationError):
        WheelFrequencies.model_validate(payload)


def test_wheel_frequencies_field_order_is_canonical() -> None:
    """Ten declared fields in canonical order, so the JSON Schema is stable."""
    canonical = [frequency.value for frequency in CANONICAL_FREQUENCY_NAMES]
    assert list(WheelFrequencies.model_fields) == canonical
    assert canonical == list(FREQUENCY_KEYS)


def test_wheel_frequencies_rejects_an_unknown_frequency_key() -> None:
    """An eleventh frequency is a contract change, not an extensible field."""
    payload = {**WHEEL_FREQUENCIES_PAYLOAD, "F11": WHEEL_FREQUENCY_PAYLOAD}
    with pytest.raises(ValidationError):
        WheelFrequencies.model_validate(payload)


def test_wheel_frequencies_round_trip_preserves_key_order() -> None:
    """``model_dump()`` re-emits the frequencies in canonical order."""
    dumped = WheelFrequencies.model_validate(WHEEL_FREQUENCIES_PAYLOAD).model_dump()
    assert list(dumped) == list(FREQUENCY_KEYS)


@pytest.mark.parametrize("share", [1.5, -0.1])
def test_wheel_frequency_rejects_out_of_range_share(share: float) -> None:
    """``share`` is a proportion bounded to ``[0.0, 1.0]``."""
    with pytest.raises(ValidationError):
        WheelFrequency.model_validate({**WHEEL_FREQUENCY_PAYLOAD, "share": share})


def test_wheel_frequency_rejects_a_negative_count() -> None:
    """``count`` is a tally, so it can never be negative."""
    with pytest.raises(ValidationError):
        WheelFrequency.model_validate({**WHEEL_FREQUENCY_PAYLOAD, "count": -1})


def test_empty_corpus_wheel_validates_with_zero_totals() -> None:
    """A freshly-initialised vault is an all-zero wheel, not an error."""
    response = WheelResponse.model_validate(
        {
            **WHEEL_RESPONSE_PAYLOAD,
            "total_classified": 0,
            "unclassified": 0,
            "wheel": EMPTY_WHEEL_FREQUENCIES_PAYLOAD,
        }
    )
    assert response.total_classified == 0
    assert response.unclassified == 0
    dumped = response.wheel.model_dump()
    assert [dumped[key]["count"] for key in FREQUENCY_KEYS] == [0] * 10
    assert [dumped[key]["share"] for key in FREQUENCY_KEYS] == [0.0] * 10


@pytest.mark.parametrize("field_name", ["total_classified", "unclassified"])
def test_wheel_response_rejects_negative_totals(field_name: str) -> None:
    """Both wheel totals are counts and are bounded below by zero."""
    with pytest.raises(ValidationError):
        WheelResponse.model_validate({**WHEEL_RESPONSE_PAYLOAD, field_name: -1})


# ---------------------------------------------------------------------------
# Group 4 -- the error envelope echoes nothing
# ---------------------------------------------------------------------------


def test_error_envelope_has_exactly_three_fields() -> None:
    """The envelope is code + message + request_id, and nothing else, ever."""
    assert set(ErrorEnvelope.model_fields) == {"code", "message", "request_id"}


@pytest.mark.parametrize("echo_key", ECHO_KEYS)
def test_error_envelope_refuses_to_echo_request_material(echo_key: str) -> None:
    """A debug key that echoes caller or vault material is a validation error."""
    payload = {**ERROR_ENVELOPE_PAYLOAD, echo_key: "would-have-been-echoed"}
    with pytest.raises(ValidationError):
        ErrorEnvelope.model_validate(payload)


@pytest.mark.parametrize("table_name", sorted(ERROR_TABLES))
def test_error_table_is_total_over_error_code(table_name: str) -> None:
    """Every error table answers for every code -- no ``KeyError`` at runtime."""
    assert set(ERROR_TABLES[table_name]) == set(ErrorCode)


@pytest.mark.parametrize(("code_value", "status"), EXPECTED_ERROR_STATUS)
def test_error_status_is_pinned(code_value: str, status: int) -> None:
    """Each error code maps to its agreed HTTP status."""
    assert ERROR_STATUS[ErrorCode(code_value)] == status


def test_every_error_status_is_an_agreed_http_code() -> None:
    """No error maps to a status outside the nine the contract publishes."""
    assert set(ERROR_STATUS.values()) <= ALLOWED_HTTP_STATUSES


def test_privacy_refused_message_is_the_read_gate_constant() -> None:
    """The refusal reason is imported from ``read_gate``, never restated.

    A copied string drifts, and a drifted refusal reason is how a refusal
    starts ranking the content the caller was not admitted to.
    """
    assert (
        ERROR_MESSAGES[ErrorCode.PRIVACY_REFUSED]
        == read_gate.GENERIC_ABOVE_CEILING_REASON
    )


@pytest.mark.parametrize("code_value", sorted(EXPECTED_ERROR_CODES))
def test_error_message_is_a_constant_string(code_value: str) -> None:
    """Messages are constants: non-empty, carrying no format placeholder."""
    message = ERROR_MESSAGES[ErrorCode(code_value)]
    assert message
    assert "{" not in message
    assert "%s" not in message


# ---------------------------------------------------------------------------
# Group 5 -- the #1082 retry policy
# ---------------------------------------------------------------------------


def test_privacy_refused_is_terminal() -> None:
    """A privacy refusal is ``TERMINAL`` -- the contract's answer to #1082.

    ``creek.journal``'s idempotent update-in-place refuses on the *existing*
    fragment's vault tier, and a remote consumer token is capped at
    ``ceiling=personal``. So once an ``external_id`` resolves to an
    intimate-escalated (or purged, or orphaned) fragment, that id is
    permanently un-sendable by any remote consumer: no amount of waiting, and
    no operator action a remote client can trigger, changes the answer.
    Marking it ``TERMINAL`` is what stops an Adepthood client looping forever
    on an entry it can never deliver. If a content-hash carve-out for the
    unchanged-resend case ever lands, that is a contract change with a minor
    bump -- not a quiet relabelling here.
    """
    assert RETRY_POLICY[ErrorCode.PRIVACY_REFUSED] is RetryDisposition.TERMINAL


def test_temporarily_unavailable_is_retryable_with_backoff() -> None:
    """Terminal-vs-transient is decided by the code alone, not by prose."""
    assert (
        RETRY_POLICY[ErrorCode.TEMPORARILY_UNAVAILABLE]
        is RetryDisposition.RETRY_WITH_BACKOFF
    )


def test_unavailable_waits_on_the_operator() -> None:
    """A missing vault needs a human, so backoff alone will never clear it."""
    assert (
        RETRY_POLICY[ErrorCode.UNAVAILABLE]
        is RetryDisposition.RETRY_AFTER_OPERATOR_ACTION
    )


@pytest.mark.parametrize(("code_value", "disposition_value"), EXPECTED_RETRY_POLICY)
def test_retry_policy_is_pinned(code_value: str, disposition_value: str) -> None:
    """Each error code carries its agreed retry disposition."""
    assert RETRY_POLICY[ErrorCode(code_value)] is RetryDisposition(disposition_value)


# ---------------------------------------------------------------------------
# Group 6 -- the fixture bundle round-trips
# ---------------------------------------------------------------------------


def test_bundle_root_exists() -> None:
    """The committed fixture bundle is present under ``docs/contracts/``."""
    assert BUNDLE_ROOT.is_dir()


def test_bundle_root_name_matches_the_declared_dir_name() -> None:
    """``BUNDLE_DIR_NAME`` names the directory that is actually committed."""
    assert BUNDLE_ROOT.name == BUNDLE_DIR_NAME


def test_capability_and_state_axes_are_pinned() -> None:
    """The fixture matrix is 19 capabilities x 7 states = 133 cells."""
    assert CAPABILITIES == (
        "capabilities",
        "journal-upsert",
        "reflections",
        "wheel",
        "upload",
        "drive-connector",
        "pipeline",
        "voice-drafts",
        "journal-withdraw",
        "letters",
        "agent-activity",
        "reading-recommendations",
        "export",
        "voice-profiles",
        "praxis",
        "stand-in-reset",
        "access-log",
        "upload-bundle",
        "completion-checks",
    )
    assert EXAMPLE_STATES == (
        "success",
        "empty",
        "refusal",
        "care-escalation",
        "malformed-input",
        "incompatible-version",
        "unavailable-service",
    )
    assert len(_matrix()) == 133


@pytest.mark.parametrize(("capability", "state"), _matrix())
def test_every_matrix_cell_has_exactly_one_example(capability: str, state: str) -> None:
    """Every ``(capability, state)`` cell is documented by one fixture file."""
    assert _example_path(capability, state).is_file()


def test_bundle_has_no_extra_example_files() -> None:
    """The examples tree holds the 28 matrix cells and nothing else."""
    examples_root = BUNDLE_ROOT / "examples"
    found = {
        path.relative_to(examples_root).as_posix()
        for path in examples_root.rglob("*")
        if path.is_file()
    }
    assert found == {f"{capability}/{state}.json" for capability, state in _matrix()}


def test_manifest_pins_the_runtime_versions() -> None:
    """The manifest publishes the runtime contract and ontology versions."""
    manifest = _load_manifest()
    assert manifest["contract_version"] == CONTRACT_VERSION
    assert manifest["ontology_version"] == ONTOLOGY_VERSION
    assert manifest["bundle"] == BUNDLE_DIR_NAME


def test_manifest_entries_are_sorted_by_path() -> None:
    """Manifest ordering is deterministic so a diff shows real changes only."""
    paths = [entry["path"] for entry in _manifest_entries()]
    assert paths == sorted(paths)


def test_manifest_lists_every_generated_file_except_itself() -> None:
    """The manifest is total over the bundle it describes, minus itself."""
    listed = {entry["path"] for entry in _manifest_entries()}
    assert listed == set(build_bundle()) - {"manifest.json"}


def test_every_manifest_entry_hashes_to_the_committed_bytes() -> None:
    """Each recorded sha256 matches the file actually on disk."""
    for entry in _manifest_entries():
        path = BUNDLE_ROOT / entry["path"]
        assert path.is_file(), f"manifest names a missing file: {entry['path']}"
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        assert digest == entry["sha256"], f"stale sha256 for {entry['path']}"


def test_every_example_validates_against_its_named_model() -> None:
    """Every fixture validates against *its own* named contract model."""
    for entry in _example_entries():
        text = (BUNDLE_ROOT / entry["path"]).read_text(encoding="utf-8")
        model = CONTRACT_MODELS[entry["model"]]
        assert isinstance(model.model_validate(json.loads(text)), model)


def test_schema_entries_carry_no_capability_or_state() -> None:
    """Schema entries are capability-agnostic, so both axes are null."""
    entries = [e for e in _manifest_entries() if e["path"].startswith("schemas/")]
    assert entries
    assert all(entry["capability"] is None for entry in entries)
    assert all(entry["state"] is None for entry in entries)


@pytest.mark.parametrize("model_name", MODEL_NAMES)
def test_schema_file_matches_the_model_json_schema(model_name: str) -> None:
    """Each committed JSON Schema is the model's own, byte for byte."""
    expected = (
        json.dumps(
            CONTRACT_MODELS[model_name].model_json_schema(),
            indent=2,
            sort_keys=True,
        )
        + "\n"
    )
    path = BUNDLE_ROOT / "schemas" / f"{model_name}.schema.json"
    assert path.read_text(encoding="utf-8") == expected


def test_retry_policy_json_mirrors_the_runtime_table() -> None:
    """``retry-policy.json`` is the runtime table serialised, not a retelling."""
    text = (BUNDLE_ROOT / "retry-policy.json").read_text(encoding="utf-8")
    assert json.loads(text) == {
        code.value: RETRY_POLICY[code].value for code in ErrorCode
    }


def test_unreachable_cells_are_the_structurally_impossible_states() -> None:
    """Only reflections and letters escalate; withdrawal and activity cannot refuse."""
    assert UNREACHABLE_CELLS == EXPECTED_UNREACHABLE_CELLS


def test_unreachable_cells_are_exactly_the_not_applicable_examples() -> None:
    """``NotApplicableExample`` marks the structurally unreachable cells only."""
    marked = {
        (entry["capability"], entry["state"])
        for entry in _example_entries()
        if entry["model"] == "NotApplicableExample"
    }
    assert marked == set(UNREACHABLE_CELLS)


@pytest.mark.parametrize(("capability", "state"), sorted(EXPECTED_UNREACHABLE_CELLS))
def test_unreachable_fixture_states_why(capability: str, state: str) -> None:
    """Each unreachable cell says *why* it is unreachable, not merely that."""
    payload = json.loads(_example_path(capability, state).read_text(encoding="utf-8"))
    example = NotApplicableExample.model_validate(payload)
    assert example.unreachable is True
    assert example.reason.strip()


def test_journal_withdraw_refusal_fixture_explains_absence_equivalence() -> None:
    """Withdrawal cannot refuse on object state without becoming an oracle."""
    payload = json.loads(
        _example_path("journal-withdraw", "refusal").read_text(encoding="utf-8")
    )
    example = NotApplicableExample.model_validate(payload)

    assert "absent-equivalent" in example.reason
    assert "acute-distress" not in example.reason


def test_committed_bundle_equals_a_fresh_build() -> None:
    """The committed bundle is byte-identical to ``build_bundle()``.

    This is what makes the bundle un-rottable: change a model and the bundle
    goes red until it is regenerated, so a cross-repo consumer reading the
    fixtures is never reading last month's contract.
    """
    on_disk = _files_on_disk()
    generated = {path: text for path, text in on_disk.items() if path != "README.md"}
    assert generated == build_bundle()


def test_build_bundle_covers_every_committed_file_except_the_readme() -> None:
    """``README.md`` is docs-owned; every other bundle file is generated."""
    assert set(build_bundle()) == set(_files_on_disk()) - {"README.md"}


def test_every_error_fixture_message_comes_from_the_table() -> None:
    """No committed error fixture invents prose outside ``ERROR_MESSAGES``.

    This is the no-echo invariant expressed over the bytes a consumer actually
    vendors. ``ErrorEnvelope.message`` is typed ``str``, so the type system
    cannot stop a fixture -- or, later, a handler copying a fixture -- from
    carrying caller-derived text. Membership in the constant table is what
    proves the message is a function of the ``code`` alone.
    """
    allowed = set(ERROR_MESSAGES.values())
    offenders = [
        entry["path"]
        for entry in _example_entries()
        if entry["model"] == "ErrorEnvelope"
        and json.loads((BUNDLE_ROOT / entry["path"]).read_text(encoding="utf-8"))[
            "message"
        ]
        not in allowed
    ]
    assert offenders == []


def test_bundle_readme_is_present() -> None:
    """The docs-owned README exists.

    Every other bundle assertion *subtracts* ``README.md`` from the file set,
    so deleting it would otherwise be invisible to this suite -- and it is the
    only place the vendoring recipe, the "do not hand-edit generated files"
    warning and the key-ordering caveat live.
    """
    assert (BUNDLE_ROOT / "README.md").is_file()


def _string_values(payload: object) -> list[str]:
    """Return every string *value* in *payload*, at any depth, ignoring keys.

    Keys are excluded deliberately: ``intimate_never_egresses`` is a promise
    the contract makes *about* intimate content, and matching it would make
    the sweep below fire on exactly the fixtures that prove the promise.
    """
    if isinstance(payload, str):
        return [payload]
    if isinstance(payload, dict):
        return [v for item in payload.values() for v in _string_values(item)]
    if isinstance(payload, list):
        return [v for item in payload for v in _string_values(item)]
    return []


def test_no_committed_fixture_carries_an_intimate_tier_value() -> None:
    """No example carries ``intimate`` as a *value*, at any depth.

    The model-level tests pin three typed fields, but a fixture is a hand-built
    payload and the security invariant is about the bytes a consumer vendors:
    no ``intimate``-tier success response may be published, and every INTIMATE
    example must be a refusal. This walks every string value of all 77
    committed examples rather than trusting the fields that happen to be typed.
    """
    offenders = [
        entry["path"]
        for entry in _example_entries()
        if any(
            "intimate" in value
            for value in _string_values(
                json.loads(
                    (BUNDLE_ROOT / entry["path"]).read_text(encoding="utf-8"),
                ),
            )
        )
    ]
    assert offenders == []


def test_write_bundle_materialises_build_bundle(tmp_path: Path) -> None:
    """``write_bundle`` writes exactly what ``build_bundle`` returns."""
    write_bundle(tmp_path)
    written = {
        path.relative_to(tmp_path).as_posix(): path.read_text(encoding="utf-8")
        for path in sorted(tmp_path.rglob("*"))
        if path.is_file()
    }
    assert written == build_bundle()


# ---------------------------------------------------------------------------
# Group 7 -- the ADR is pinned to the code
# ---------------------------------------------------------------------------


def test_adr_exists() -> None:
    """The #1072 decision record is committed."""
    assert ADR_PATH.is_file()


def test_adr_publishes_the_runtime_contract_version() -> None:
    """The ADR's ``Contract version`` line equals ``CONTRACT_VERSION``."""
    text = ADR_PATH.read_text(encoding="utf-8")
    match = re.search(ADR_CONTRACT_VERSION_PATTERN, text)
    assert match is not None, "ADR has no '- **Contract version**: `...`' line"
    assert match.group("v") == CONTRACT_VERSION


def test_adr_publishes_the_runtime_ontology_version() -> None:
    """The ADR's ``Ontology version`` line equals ``ONTOLOGY_VERSION``."""
    text = ADR_PATH.read_text(encoding="utf-8")
    match = re.search(ADR_ONTOLOGY_VERSION_PATTERN, text)
    assert match is not None, "ADR has no '- **Ontology version**: `...`' line"
    assert match.group("v") == ONTOLOGY_VERSION


def test_contract_minor_is_derived_from_the_runtime_version() -> None:
    """``CONTRACT_MINOR`` is ``CONTRACT_VERSION``'s major.minor, not a literal.

    The exact-minor compatibility rule is the whole point of the version gate,
    so the minor a client negotiates against must be a function of the version
    the server actually speaks. Pinned here because several contract rules are
    explicitly scoped to 0.2 -- ``essay_grounded`` may only be ``False``, and
    ``NotApplicableExample`` marks structurally unreachable cells -- and each
    is owed a re-examination when ``CONTRACT_VERSION`` moves.
    """
    assert ".".join(CONTRACT_VERSION.split(".")[:2]) == CONTRACT_MINOR
    assert CONTRACT_MINOR in SUPPORTED_CONTRACT_MINORS


def test_adr_publishes_the_negotiable_contract_minor() -> None:
    """The ADR's own version block agrees with the negotiated minor."""
    text = ADR_PATH.read_text(encoding="utf-8")
    match = re.search(ADR_CONTRACT_VERSION_PATTERN, text)
    assert match is not None
    assert ".".join(match.group("v").split(".")[:2]) == CONTRACT_MINOR


def test_decisions_index_lists_the_adr() -> None:
    """The decisions index links the new ADR, so it is discoverable."""
    assert DECISIONS_INDEX.is_file()
    assert ADR_PATH.name in DECISIONS_INDEX.read_text(encoding="utf-8")


@pytest.mark.parametrize("token", ["#757", "1082", "1071", "1072"])
def test_adr_carries_its_required_cross_references(token: str) -> None:
    """The ADR names the confidential-hosting link and its sibling issues."""
    assert token in ADR_PATH.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# Group 8 -- routed_tier is not an oracle (SECURITY-LOAD-BEARING)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("ceiling", "tier"), _admitted_ceiling_tier_pairs())
def test_routed_tier_is_a_constant_function_of_the_declared_ceiling(
    ceiling: TierCeiling, tier: PrivacyTier
) -> None:
    """``routed_tier`` carries zero bits about the content's own tier.

    For every ceiling ``/v1`` permits (``open`` and ``personal`` -- the remote
    cap), and every :class:`~creek.models.PrivacyTier` that ceiling admits, the
    routing tier is one and the same value: ``CEILING_ROUTING_TIER[ceiling]``.
    The caller already knows the ceiling -- they declared it -- so echoing
    ``routed_tier`` back to them discloses nothing they did not supply. That is
    exactly what makes exposing the field on
    :class:`~creek_mcp.api.models.ReflectionResponse` safe.

    The invariant holds because ``routing_tier`` takes the *more sensitive* of
    the ceiling-derived tier and the content tier, and an admitted tier is by
    definition no more sensitive than its ceiling. It would break the moment a
    ceiling admitted a tier ranking above it -- at which point ``routed_tier``
    becomes a one-bit tier oracle over the corpus.

    If this test ever fails, remove ``routed_tier`` from
    ``ReflectionResponse``. Do not relax the assertion.
    """
    assert routing_tier(ceiling, tier) is CEILING_ROUTING_TIER[ceiling]


def test_admitted_ceiling_tier_sweep_is_not_vacuous() -> None:
    """The non-oracle sweep covers both remote ceilings and several tiers."""
    pairs = _admitted_ceiling_tier_pairs()
    assert {ceiling for ceiling, _ in pairs} == set(policy.REMOTE_ADMITTED_CEILINGS)
    assert len(pairs) >= 4


def test_routed_tier_never_reports_intimate_for_a_remote_ceiling() -> None:
    """No ceiling ``/v1`` permits can route intimate, so none can report it."""
    pairs = _admitted_ceiling_tier_pairs()
    assert PrivacyTier.INTIMATE not in {routing_tier(c, t) for c, t in pairs}


# ---------------------------------------------------------------------------
# Group 9 -- essay_grounded
# ---------------------------------------------------------------------------


def test_essay_grounded_is_required() -> None:
    """``essay_grounded`` has no default: a producer must state it explicitly."""
    payload = {
        key: value
        for key, value in REFLECTION_RESPONSE_PAYLOAD.items()
        if key != "essay_grounded"
    }
    with pytest.raises(ValidationError):
        ReflectionResponse.model_validate(payload)


def test_essay_grounded_true_is_rejected() -> None:
    """No grounded-essay path exists at contract 0.2, so ``True`` is a bug.

    Lifting this validator is a capability the consumer can detect, so it
    needs a contract minor bump -- not a quiet relaxation of the field.
    """
    payload = {**REFLECTION_RESPONSE_PAYLOAD, "essay_grounded": True}
    with pytest.raises(ValidationError):
        ReflectionResponse.model_validate(payload)


@pytest.mark.parametrize("essay", [None, "One paragraph, ungrounded, in voice."])
def test_essay_grounded_false_validates_with_or_without_an_essay(
    essay: str | None,
) -> None:
    """``essay_grounded=False`` is the only admissible value at 0.2."""
    response = ReflectionResponse.model_validate(
        {**REFLECTION_RESPONSE_PAYLOAD, "essay": essay, "essay_grounded": False}
    )
    assert response.essay_grounded is False
    assert response.essay == essay


def test_essay_defaults_to_none_when_omitted() -> None:
    """``essay`` is optional; ``essay_grounded`` is not."""
    payload = {
        key: value
        for key, value in REFLECTION_RESPONSE_PAYLOAD.items()
        if key != "essay"
    }
    response = ReflectionResponse.model_validate(payload)
    assert response.essay is None
    assert response.essay_grounded is False


# ---------------------------------------------------------------------------
# Group 10 -- intimate is structurally unreachable
# ---------------------------------------------------------------------------


def test_journal_upsert_request_rejects_an_intimate_tier() -> None:
    """A remote consumer cannot even express an intimate write."""
    payload = {**JOURNAL_UPSERT_REQUEST_PAYLOAD, "tier": "intimate"}
    with pytest.raises(ValidationError):
        JournalUpsertRequest.model_validate(payload)


def test_journal_upsert_response_rejects_an_intimate_tier() -> None:
    """Nor can the server express one back on the same field."""
    payload = {**JOURNAL_UPSERT_RESPONSE_PAYLOAD, "tier": "intimate"}
    with pytest.raises(ValidationError):
        JournalUpsertResponse.model_validate(payload)


def test_reflection_response_rejects_an_intimate_routed_tier() -> None:
    """``routed_tier`` cannot say ``intimate`` on a remote-only surface."""
    payload = {**REFLECTION_RESPONSE_PAYLOAD, "routed_tier": "intimate"}
    with pytest.raises(ValidationError):
        ReflectionResponse.model_validate(payload)


def test_tier_model_rejects_a_false_never_egresses_claim() -> None:
    """``intimate_never_egresses`` is a ``Literal[True]`` promise, not a flag."""
    payload = {**TIER_MODEL_PAYLOAD, "intimate_never_egresses": False}
    with pytest.raises(ValidationError):
        TierModel.model_validate(payload)


def test_tier_model_rejects_a_non_open_default() -> None:
    """The advertised default ceiling is ``open`` -- the most restrictive one."""
    payload = {**TIER_MODEL_PAYLOAD, "default": "personal"}
    with pytest.raises(ValidationError):
        TierModel.model_validate(payload)


# ---------------------------------------------------------------------------
# Group 11 -- care signal fidelity and request rules
# ---------------------------------------------------------------------------


def test_care_signal_model_tracks_the_runtime_constant() -> None:
    """``CareSignal`` validates ``creek.care.guardrail.CARE_SIGNAL`` itself."""
    signal = CareSignal.model_validate(CARE_SIGNAL)
    expected_names = [resource["name"] for resource in CARE_SIGNAL["resources"]]
    expected_contacts = [rsrc["contact"] for rsrc in CARE_SIGNAL["resources"]]
    assert signal.kind == CARE_SIGNAL["kind"]
    assert signal.message == CARE_SIGNAL["message"]
    assert [resource.name for resource in signal.resources] == expected_names
    assert [resource.contact for resource in signal.resources] == expected_contacts


def test_care_escalation_response_carries_the_runtime_care_signal() -> None:
    """The escalation envelope wraps the real signal, never an abridged copy."""
    response = CareEscalationResponse.model_validate(CARE_ESCALATION_RESPONSE_PAYLOAD)
    expected = CareSignal.model_validate(CARE_SIGNAL)
    assert response.status is ReflectionStatus.ESCALATE
    assert response.care_signal.model_dump() == expected.model_dump()


def test_care_resource_requires_a_contact() -> None:
    """A resource with no contact would dead-end the person reading it."""
    with pytest.raises(ValidationError):
        CareResource.model_validate({"name": CARE_RESOURCE_PAYLOAD["name"]})


def test_reflection_request_rejects_both_content_and_entry_ref() -> None:
    """Supplying both sources is ambiguous, so it is refused rather than ranked."""
    payload = {
        "content": "I keep saying yes.",
        "entry_ref": "frag-2026-07-31-ridge-fog",
        "max_notes": 3,
    }
    with pytest.raises(ValidationError):
        ReflectionRequest.model_validate(payload)


def test_reflection_request_rejects_neither_content_nor_entry_ref() -> None:
    """A request with nothing to reflect on is a client bug, not an empty result."""
    with pytest.raises(ValidationError):
        ReflectionRequest.model_validate({"max_notes": 3})


@pytest.mark.parametrize("field_name", ["content", "entry_ref"])
def test_reflection_request_accepts_exactly_one_source(field_name: str) -> None:
    """Exactly one of ``content`` / ``entry_ref`` is the admissible shape."""
    request = ReflectionRequest.model_validate({field_name: "a single source"})
    assert getattr(request, field_name) == "a single source"


def test_reflection_request_max_notes_defaults_to_three() -> None:
    """``max_notes`` defaults to 3 so a minimal request is well-defined."""
    assert ReflectionRequest.model_validate({"content": "a line"}).max_notes == 3


@pytest.mark.parametrize("max_notes", [0, 11])
def test_reflection_request_rejects_out_of_range_max_notes(max_notes: int) -> None:
    """``max_notes`` is bounded to ``[1, 10]`` at the boundary, not near it."""
    payload = {"content": "a line", "max_notes": max_notes}
    with pytest.raises(ValidationError):
        ReflectionRequest.model_validate(payload)


@pytest.mark.parametrize("max_notes", [1, 10])
def test_reflection_request_accepts_the_inclusive_bounds(max_notes: int) -> None:
    """Both bounds are inclusive, so 1 and 10 are valid requests."""
    request = ReflectionRequest.model_validate(
        {"content": "a line", "max_notes": max_notes}
    )
    assert request.max_notes == max_notes


@pytest.mark.parametrize("content", ["", "   ", "\n\t "])
def test_journal_upsert_request_rejects_blank_content(content: str) -> None:
    """A whitespace-only entry creates an empty fragment, so it is refused."""
    payload = {**JOURNAL_UPSERT_REQUEST_PAYLOAD, "content": content}
    with pytest.raises(ValidationError):
        JournalUpsertRequest.model_validate(payload)


def test_journal_upsert_request_timestamp_is_optional() -> None:
    """``timestamp`` defaults to ``None`` so the server may stamp it."""
    payload = {
        key: value
        for key, value in JOURNAL_UPSERT_REQUEST_PAYLOAD.items()
        if key != "timestamp"
    }
    assert JournalUpsertRequest.model_validate(payload).timestamp is None


# ---------------------------------------------------------------------------
# Group 12 -- layering
# ---------------------------------------------------------------------------


def test_creek_package_sweep_is_not_vacuous() -> None:
    """The ``creek/`` layering sweep actually has sources to walk."""
    assert "creek-tools/creek/models.py" in CREEK_SOURCES


@pytest.mark.parametrize("relative_path", CREEK_SOURCES)
def test_creek_package_never_imports_creek_mcp(relative_path: str) -> None:
    """The domain layer never depends on the MCP layer (#1032)."""
    source = (REPO_ROOT / relative_path).read_text(encoding="utf-8")
    assert "creek_mcp" not in _imported_roots(source)


def test_api_package_contains_python_sources() -> None:
    """``creek_mcp/api/`` exists and ships modules -- guards the sweep below."""
    assert _api_sources(), "creek_mcp/api/ has no Python sources to check"


@pytest.mark.parametrize("forbidden", sorted(FORBIDDEN_API_IMPORTS))
def test_api_package_imports_no_web_framework(forbidden: str) -> None:
    """The models layer stays framework-free so #1074 can choose freely."""
    offenders = [
        path.relative_to(REPO_ROOT).as_posix()
        for path in _api_sources()
        if forbidden in _imported_roots(path.read_text(encoding="utf-8"))
    ]
    assert offenders == []


def test_models_module_reads_no_files() -> None:
    """``models.py`` opens nothing -- the #1079 "no third tier reader" claim.

    Its module docstring promises that nothing here reads a fragment's
    ``privacy_tier``. #1079 is open precisely because two readers of the same
    note already disagree, so a *third* one appearing inside the wire
    vocabulary would be the same bug one layer out. The claim is cheap to make
    in prose and easy to break with one convenience helper, so it is pinned by
    AST: no call in ``models.py`` may name a file-reading builtin or
    ``Path`` method.
    """
    source = (API_PACKAGE / "models.py").read_text(encoding="utf-8")
    readers = {"open", "read_text", "read_bytes", "read", "load", "safe_load"}
    called = {
        node.func.id if isinstance(node.func, ast.Name) else node.func.attr
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name | ast.Attribute)
    }
    assert called & readers == set()


def test_every_contract_version_earns_a_change_log_row() -> None:
    """The running version is documented in the ADR's change log (#1246).

    A bump with no row is a version string a consumer cannot interpret:
    they can see the number moved and not what moved with it. The two
    existing ADR pins check the *header* line; this one checks that the
    table a consumer actually reads to decide whether to care has caught
    up too.
    """
    text = ADR_PATH.read_text(encoding="utf-8")
    row = rf"^\| `{re.escape(CONTRACT_VERSION)}` \| \d{{4}}-\d{{2}}-\d{{2}} \| \S"
    assert re.search(row, text, re.MULTILINE) is not None, (
        f"the change log has no row for {CONTRACT_VERSION}"
    )


def test_the_compatibility_window_only_ever_widens() -> None:
    """Every minor ever served is still served (#1023, #1246, #1372, #1494).

    :data:`SUPPORTED_CONTRACT_MINORS` is the promise that a bump does
    not strand existing clients, and the promise is only worth anything
    if it is checked *per bump* rather than restated. Each entry here
    was the current minor once; dropping one means a client that used
    to be answered now gets ``incompatible_version``, which is a
    deliberate breaking change and must not happen by omission when
    somebody bumps :data:`CONTRACT_VERSION` and forgets this tuple.

    ``0.4`` joins the list at the 0.5 bump (#1372, the advisory fields on
    ``creek.journal`` / ``creek.upload`` / ``creek.link``); ``0.5`` joins it
    at the 0.6 bump (#1453, the two ``creek.purge.*`` erasure counters). Each
    is the case this guard exists for: the tuple's head entry is *derived*
    from :data:`CONTRACT_VERSION`, so bumping the version and nothing else
    silently shifts the outgoing minor out of the window rather than widening
    it, and every live Adepthood consumer still sending it starts being
    refused. Neither change warranted that — 0.5's one new ``/v1`` field is
    optional and omitted when empty, and 0.6 moved no ``/v1`` shape at all.

    ``0.6`` joins at the 0.7 bump (#1494, ``tier`` becoming mandatory on
    ``creek.journal`` and ``creek.upload``). That one is the sharpest case in
    the list for widening rather than shifting: the break is real, but it is
    real only on MCP. ``JournalUpsertRequest.tier`` never had a default and
    ``creek.upload`` has no ``/v1`` route, so a ``0.6``-pinned ``/v1`` client
    was already sending exactly what the new contract demands — shifting the
    window would refuse it over a change it cannot express.

    ``0.7`` joins at the 0.12 bump (#1292), and it is here as a **repair**
    rather than as that bump's own pin: it was retired at 0.8 and named by
    neither this test nor the hand-typed per-bump guard of the time, which
    asserted only ``0.10``/``0.9``/``0.8``. Four bumps passed with nothing checking it.
    That gap is the reason
    :func:`test_every_minor_below_the_current_one_is_still_served` now
    derives the whole range instead of trusting either hand-typed list.

    ``0.11`` joins at the same bump as its own per-bump pin. #1292 adds one
    typed integer key to one MCP tool's ``statistics`` object and moves no
    ``/v1`` shape whatsoever, so a ``0.11`` client meets nothing new on any
    route it calls.
    """
    for retired_minor in ("0.2", "0.3", "0.4", "0.5", "0.6", "0.7", "0.11"):
        assert retired_minor in SUPPORTED_CONTRACT_MINORS


# ---------------------------------------------------------------------------
# Group 12 -- the compiled layer on the reflection surface (contract 0.9, #873)
# ---------------------------------------------------------------------------


def test_praxis_kind_mirrors_the_vaults_own_vocabulary() -> None:
    """``PraxisKind`` tracks :class:`creek.models.PraxisType` instead of copying it.

    A wire enum that drifted would either refuse a legitimate page on the way
    out, or admit a value the vault never sanctioned.
    """
    assert {kind.value for kind in PraxisKind} == {kind.value for kind in PraxisType}


def test_praxis_lifecycle_mirrors_the_vaults_own_statuses() -> None:
    """``PraxisLifecycle`` tracks :class:`creek.models.PraxisStatus`."""
    assert {status.value for status in PraxisLifecycle} == {
        status.value for status in PraxisStatus
    }


def test_the_published_related_bounds_match_the_producer() -> None:
    """The schema's ``maxItems`` is the bound the producer actually keeps.

    ``creek_mcp/api/models.py`` restates the two bounds rather than importing
    them, because it must stay free of vault readers (#1079). This is what
    stops the restatement drifting into a published schema that promises a
    ceiling the producer does not enforce -- which would be a contract that
    lies rather than one that merely differs.
    """
    schema = ReflectionResponse.model_json_schema()
    praxis = schema["properties"]["related_praxis"]["anyOf"][0]
    eddies = schema["properties"]["related_eddies"]["anyOf"][0]
    assert praxis["maxItems"] == MAX_RELATED_PRAXIS
    assert eddies["maxItems"] == MAX_RELATED_EDDIES
    for model in (ReflectionResponse, LetterResponse):
        threads = model.model_json_schema()["properties"]["related_threads"]
        assert threads["anyOf"][0]["maxItems"] == MAX_RELATED_THREADS
    letter = LetterResponse.model_json_schema()["properties"]
    assert letter["related_praxis"]["anyOf"][0]["maxItems"] == MAX_RELATED_PRAXIS
    assert letter["related_eddies"]["anyOf"][0]["maxItems"] == MAX_RELATED_EDDIES


def test_thread_lifecycle_tracks_the_domain_thread_status() -> None:
    """``ThreadLifecycle`` is the wire twin of :class:`creek.models.ThreadStatus`."""
    assert {status.value for status in ThreadLifecycle} == {
        status.value for status in ThreadStatus
    }


def test_related_threads_round_trip_and_refuse_their_bound() -> None:
    """A thread validates with its closed status, and a third one is refused."""
    response = ReflectionResponse.model_validate(
        {**REFLECTION_RESPONSE_PAYLOAD, "related_threads": [RELATED_THREAD_PAYLOAD]}
    )

    assert response.related_threads is not None
    assert response.related_threads[0].status is ThreadLifecycle.ACTIVE
    with pytest.raises(ValidationError):
        ReflectionResponse.model_validate(
            {
                **REFLECTION_RESPONSE_PAYLOAD,
                "related_threads": [RELATED_THREAD_PAYLOAD] * (MAX_RELATED_THREADS + 1),
            }
        )
    with pytest.raises(ValidationError):
        RelatedThread.model_validate({**RELATED_THREAD_PAYLOAD, "status": "stalled"})
    with pytest.raises(ValidationError):
        RelatedThread.model_validate({**RELATED_THREAD_PAYLOAD, "body": "leak"})


def test_the_related_fields_are_optional_and_default_absent() -> None:
    """A 0.8-shaped payload still validates, and the fields read as absent.

    The whole compatibility claim of contract 0.9, asserted on the model that
    the published schema is generated from.
    """
    response = ReflectionResponse.model_validate(REFLECTION_RESPONSE_PAYLOAD)

    assert response.related_praxis is None
    assert response.related_eddies is None
    assert "related_praxis" not in REFLECTION_RESPONSE_PAYLOAD


def test_the_related_fields_round_trip_when_present() -> None:
    """The populated shape validates and keeps its closed enums."""
    response = ReflectionResponse.model_validate(
        {
            **REFLECTION_RESPONSE_PAYLOAD,
            "related_praxis": [RELATED_PRAXIS_PAYLOAD],
            "related_eddies": [RELATED_EDDY_PAYLOAD],
        }
    )

    assert response.related_praxis is not None
    assert response.related_praxis[0].praxis_type is PraxisKind.PRACTICE
    assert response.related_praxis[0].status is PraxisLifecycle.ACTIVE
    assert response.related_eddies is not None
    assert (
        response.related_eddies[0].fragment_count
        == RELATED_EDDY_PAYLOAD["fragment_count"]
    )


@pytest.mark.parametrize(
    ("field", "payload"),
    [
        ("related_praxis", [RELATED_PRAXIS_PAYLOAD] * (MAX_RELATED_PRAXIS + 1)),
        ("related_eddies", [RELATED_EDDY_PAYLOAD] * (MAX_RELATED_EDDIES + 1)),
    ],
    ids=["praxis", "eddies"],
)
def test_the_related_fields_refuse_more_than_their_bound(
    field: str, payload: list[dict[str, Any]]
) -> None:
    """The bound is enforced by the model, not merely documented by it."""
    with pytest.raises(ValidationError):
        ReflectionResponse.model_validate(
            {**REFLECTION_RESPONSE_PAYLOAD, field: payload}
        )


def test_a_related_praxis_outside_the_vocabulary_is_refused() -> None:
    """A hand-edited ``praxis_type`` cannot be laundered onto the wire."""
    with pytest.raises(ValidationError):
        ReflectionResponse.model_validate(
            {
                **REFLECTION_RESPONSE_PAYLOAD,
                "related_praxis": [
                    {**RELATED_PRAXIS_PAYLOAD, "praxis_type": "aspiration"}
                ],
            }
        )


def test_a_related_eddy_cannot_report_a_negative_fragment_count() -> None:
    """``fragment_count`` is a tally, so the schema refuses a negative one."""
    with pytest.raises(ValidationError):
        ReflectionResponse.model_validate(
            {
                **REFLECTION_RESPONSE_PAYLOAD,
                "related_eddies": [{**RELATED_EDDY_PAYLOAD, "fragment_count": -1}],
            }
        )


def test_the_committed_empty_reflection_fixture_omits_the_related_fields() -> None:
    """The published ``empty`` fixture is the pre-0.9 shape, byte-for-byte.

    Read off the committed file rather than the builder, because it is the
    committed file a cross-repo consumer vendors. If the route ever starts
    emitting ``related_praxis: []``, this and the byte-identical fixture both
    go red -- which is the point: "absent, not empty" is the compatibility
    promise, and a promise nothing checks is prose.
    """
    fixture = json.loads(
        (BUNDLE_ROOT / "examples" / "reflections" / "empty.json").read_text()
    )

    assert "related_praxis" not in fixture
    assert "related_eddies" not in fixture
    assert fixture["essay"] is None, "essay must keep its explicit null"


def test_the_committed_success_reflection_fixture_shows_the_populated_shape() -> None:
    """A consumer can write its parser against a fixture that actually has them."""
    fixture = json.loads(
        (BUNDLE_ROOT / "examples" / "reflections" / "success.json").read_text()
    )

    assert len(fixture["related_praxis"]) <= MAX_RELATED_PRAXIS
    assert len(fixture["related_eddies"]) <= MAX_RELATED_EDDIES
    ReflectionResponse.model_validate(fixture)


OVERLAP_POLICY_HEADING = "## Version overlap policy (R2-5)"
"""The contract README heading that publishes owner decision R2-5."""


def _minor_parts(minor: str) -> tuple[int, int]:
    """Split a ``major.minor`` string into integers, so ``0.10`` sorts above ``0.9``."""
    major, number = minor.split(".")
    return int(major), int(number)


def _previous_minor(current: str, served: tuple[str, ...]) -> str | None:
    """Return the minor R2-5 calls "the one before" *current*, or ``None``.

    Within a major that is ``major.(minor - 1)``, a pure function of
    *current*. Across a major boundary (``1.0``) there is no arithmetic
    predecessor, so it is the highest previous-major minor in *served* --
    and ``None`` when none is, which is itself the R2-5 violation.
    """
    major, number = _minor_parts(current)
    if number > 0:
        return f"{major}.{number - 1}"
    previous_major = [m for m in served if _minor_parts(m)[0] == major - 1]
    return max(previous_major, key=_minor_parts, default=None)


@pytest.mark.parametrize(
    ("current", "served", "expected"),
    [
        ("0.26", ("0.26", "0.25"), "0.25"),
        ("0.10", ("0.10",), "0.9"),
        ("1.0", ("1.0", "0.9", "0.31", "0.4"), "0.31"),
        ("1.0", ("1.0",), None),
    ],
)
def test_previous_minor_rule(
    current: str, served: tuple[str, ...], expected: str | None
) -> None:
    """The derivation the R2-5 guard leans on is itself pinned.

    Integer comparison matters at the major boundary for the same reason it
    does in :func:`minor_at_least`: read as text, ``"0.31"`` sorts below
    ``"0.4"``.
    """
    assert _previous_minor(current, served) == expected


def test_the_immediately_previous_minor_is_always_served() -> None:
    """R2-5: Creek serves its pinned minor and the one before, at least.

    Owner decision R2-5 (adepthood
    ``prompts/claude-comms/2026-10-27-release-decisions.md``) is the floor the
    contract promises: Adepthood moves its pin only after every vault reports
    the new minor, so a vault on minor N must still answer a client pinned to
    N-1 or the pin-advance window breaks.

    Both sides are *derived* -- the current minor from
    :data:`~creek_mcp.contract.CONTRACT_VERSION` via :data:`CONTRACT_MINOR`,
    the previous one from :func:`_previous_minor` -- so no bump can leave this
    guard asserting a stale literal. Its hand-typed predecessor did exactly
    that: written at 0.24 it asserted ``"0.23"``, and when the window head
    moved on the minor immediately before it was guarded by nothing derived.
    The wider widen-only practice is pinned separately by
    :func:`test_every_minor_below_the_current_one_is_still_served`; this test
    is the published policy's own guard and holds even if that practice ever
    changes deliberately.
    """
    assert SUPPORTED_CONTRACT_MINORS[0] == CONTRACT_MINOR
    previous = _previous_minor(CONTRACT_MINOR, SUPPORTED_CONTRACT_MINORS)
    assert previous is not None, (
        f"R2-5: no minor before {CONTRACT_MINOR} is served at all"
    )
    assert previous in SUPPORTED_CONTRACT_MINORS, (
        f"R2-5: contract {CONTRACT_MINOR} must still serve the previous minor "
        f"{previous}, or every Adepthood still pinned to it is refused "
        "incompatible_version before the fleet has converged.\n"
        f"served: {list(SUPPORTED_CONTRACT_MINORS)}"
    )


def test_bundle_readme_publishes_the_version_overlap_policy() -> None:
    """The contract README carries the R2-5 overlap policy a consumer reads.

    The same pin style as :func:`test_adr_publishes_the_runtime_contract_version`:
    the policy is only a promise if the published bundle states it, and the
    README is excluded from the bundle round-trip, so nothing else would notice
    the section being deleted. It must also point at the ADR, whose
    exact-minor sentence predates ``supported_contract_minors`` negotiation.
    """
    text = (BUNDLE_ROOT / "README.md").read_text(encoding="utf-8")
    assert OVERLAP_POLICY_HEADING in text
    section = text.split(OVERLAP_POLICY_HEADING, 1)[1].split("\n## ", 1)[0]
    assert "supported_contract_minors" in section
    assert ADR_PATH.name in section


def test_every_minor_below_the_current_one_is_still_served() -> None:
    """No minor from ``0.2`` up to the running one has fallen out of the window.

    The two hand-typed guards above are per-bump pins: each names the minors
    somebody remembered to write down, so each is only as complete as the
    author of that bump was. That is not a hypothetical failure mode —
    ``0.7`` was named by neither of them until #1292 went looking, because
    the bump that retired it did not extend either list.

    This one cannot fall behind, because it derives the range from
    :data:`CONTRACT_MINOR` instead of restating it: every bump automatically
    widens what it demands. Comparison is componentwise **as integers**, for
    the same reason :func:`minor_at_least` is — read as text, ``"0.10"``
    sorts below ``"0.8"``, so a lexical range would silently stop covering
    the double-digit minors at exactly the point they started existing.

    Subset rather than equality: the window may legitimately hold entries
    this range does not generate, and narrowing it is the thing being
    guarded against, not widening it.
    """
    highest = int(CONTRACT_MINOR.split(".")[1])
    expected = {f"0.{minor}" for minor in range(2, highest + 1)}

    assert expected <= set(SUPPORTED_CONTRACT_MINORS), (
        "a minor that was once the current one has fallen out of the "
        "compatibility window, so every client still sending it is now "
        "answered incompatible_version. Dropping a minor is a deliberate "
        "breaking change; it must never happen by omission at a bump.\n\n"
        f"missing: {sorted(expected - set(SUPPORTED_CONTRACT_MINORS))}\n"
        f"served: {list(SUPPORTED_CONTRACT_MINORS)}"
    )


def test_pipeline_totals_list_every_stage_and_nothing_else() -> None:
    """``totals`` is counts and the closed stage vocabulary: no name can ride it.

    Every stage must have a row (so a consumer never infers one from absence),
    a count cannot be negative, and neither model accepts a key that could
    carry a filename, id or path (#2147).
    """
    totals = PipelineTotals.model_validate(_PIPELINE_TOTALS_PAYLOAD)

    assert [row.stage for row in totals.stages] == list(PipelineStage)
    assert totals.stages[0].covered == totals.documents
    with pytest.raises(ValidationError):
        PipelineTotals.model_validate(
            {
                **_PIPELINE_TOTALS_PAYLOAD,
                "stages": _PIPELINE_TOTALS_PAYLOAD["stages"][1:],
            }
        )
    with pytest.raises(ValidationError):
        PipelineTotals.model_validate({**_PIPELINE_TOTALS_PAYLOAD, "documents": -1})
    with pytest.raises(ValidationError):
        PipelineTotals.model_validate({**_PIPELINE_TOTALS_PAYLOAD, "filename": "x.md"})
    for key in ("covered", "partial", "failed"):
        with pytest.raises(ValidationError):
            PipelineStageTotal.model_validate(
                {**_PIPELINE_STAGE_TOTAL_PAYLOAD, key: -1}
            )
    with pytest.raises(ValidationError):
        PipelineStageTotal.model_validate(
            {**_PIPELINE_STAGE_TOTAL_PAYLOAD, "external_id": "up-1"}
        )


def test_pipeline_totals_are_optional_so_an_earlier_body_still_validates() -> None:
    """A 0.34 body has no ``totals``; the model reads that as withheld."""
    payload = {
        key: value
        for key, value in HAPPY_PAYLOADS["PipelineStatusResponse"].items()
        if key != "totals"
    }

    assert PipelineStatusResponse.model_validate(payload).totals is None
    schema = PipelineStatusResponse.model_json_schema()
    assert "totals" not in schema["required"]


def test_every_pipeline_status_example_validates_against_its_model() -> None:
    """The two ``pipeline-status/`` examples sit outside the matrix yet still
    validate against ``PipelineStatusResponse`` and list every folder (#2124)."""
    model = CONTRACT_MODELS["PipelineStatusResponse"]
    entries = [
        entry
        for entry in _manifest_entries()
        if entry["path"].startswith("pipeline-status/")
    ]
    assert sorted(entry["path"] for entry in entries) == [
        "pipeline-status/empty.json",
        "pipeline-status/success.json",
    ]
    for entry in entries:
        assert entry["model"] == "PipelineStatusResponse"
        text = (BUNDLE_ROOT / entry["path"]).read_text(encoding="utf-8")
        parsed = model.model_validate(json.loads(text))
        assert isinstance(parsed, PipelineStatusResponse)
        assert parsed.totals is not None
        assert parsed.totals.stages[0].covered == parsed.totals.documents
