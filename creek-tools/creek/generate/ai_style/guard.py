"""Voice-fidelity guard for ``creek draft``: sanitize, measure, report (FEAT-040.9).

After a draft is composed, this guard:

1. **Sanitizes** (FEAT-040.3/.4) — mechanical and markup artifacts repaired,
   typography normalised only against the user's own grain.
2. **Measures** (FEAT-040.5/.6/.7) against the voice fingerprint, producing a
   :class:`~creek.generate.ai_style.model.ScanReport` with a scalar
   ``voice_distance`` and directional (over/under-use) findings.
3. **Reports** the measurement: frontmatter fields on the saved draft and one
   plain-words line on stderr.

**The AI-style tells are report-only measurements** (owner decision on #2162).
They never pass, fail, block, reject or rewrite a draft. Until #2162 a
distance over :attr:`~creek.config.AIStyleConfig.voice_distance_upper`
triggered a model rewrite and the same distance decided whether to keep it,
which let a regex catalog stand in for a judgment of the prose. That loop and
its two config keys (``voice_distance_target``, ``max_revision_passes``) are
gone; the composed body is saved as composed (after sanitizing) and the
distance travels with it for the owner to read.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, TypedDict

from creek.generate.ai_style.sanitize_typography import sanitize
from creek.generate.ai_style.scanner import scan

if TYPE_CHECKING:
    from collections.abc import Sequence

    from creek.config import AIStyleConfig
    from creek.generate.ai_style.model import Finding, VoiceFingerprint

VOICE_DISTANCE_KEY = "voice_distance"
"""Frontmatter key for the final scalar voice distance."""

VOICE_FINDINGS_KEY = "voice_findings"
"""Frontmatter key for the residual per-finding list."""

VOICE_GUARD_STATUS_KEY = "voice_guard_status"
"""Frontmatter key for the machine-readable guard outcome.

Always present once the guard (or its draft-path caller) has run, so a draft
never carries an unexplained measurement or a silent gap. Values:
``skipped:disabled`` / ``skipped:no_fingerprint`` / ``skipped:thin_fingerprint``
(the draft-path skip reasons) and :data:`VOICE_GUARD_MEASURED`. Drafts saved
before #2162 may carry the retired rewrite-loop codes (``rewritten``,
``measured_only:*``); they are read back verbatim, never reinterpreted."""

VOICE_GUARD_MEASURED = "measured"
"""Status for a draft the guard sanitized and measured.

The only outcome of a guard that ran: the measurement is reported and the
body is never changed because of it (#2162).
"""

_STATUS_IN_WORDS: dict[str, str] = {
    VOICE_GUARD_MEASURED: "measured and reported, never used to change the draft",
    "skipped:disabled": "skipped — turned off in config",
    "skipped:no_fingerprint": (
        "skipped — no voice fingerprint yet; run `creek report --type fingerprint` "
        "to build one"
    ),
    "skipped:thin_fingerprint": (
        "skipped — not enough of your writing yet to measure against"
    ),
}
"""Plain-words rendering of each :data:`VOICE_GUARD_STATUS_KEY` value.

The frontmatter keeps the machine code; anything printed for the owner goes
through :func:`status_in_words` so they read a sentence, not an enum.
"""


def status_in_words(status: str) -> str:
    """Return the owner-facing wording for a guard *status* code.

    Unknown codes are returned unchanged so a new status is never silently
    hidden behind a blank.
    """
    return _STATUS_IN_WORDS.get(status, status)


class VoiceFindingEntry(TypedDict):
    """Frontmatter shape for one residual voice-fidelity finding.

    Mirrors :class:`~creek.generate.ai_style.model.Finding` minus the raw
    span (redundant with ``line``/``excerpt``). A ``TypedDict`` lets
    ``mypy --strict`` catch key typos at the call site.
    """

    tell_id: str
    category: str
    feature_key: str
    line: int
    excerpt: str
    draft_rate: float
    user_rate: float | None
    direction: str
    message: str


@dataclass(frozen=True)
class VoiceFidelityReport:
    """The guard's measurement of one draft.

    Attributes:
        body: The sanitized body. This is what ``save_draft`` writes; the
            measurement below never changes it.
        voice_distance: The aggregate distance from the user's voice in
            ``[0, 1]``. ``0.0`` means no tell family diverged past its own
            margin — which is exactly when ``findings`` is empty (#1936).
        findings: The directional divergences the scan reported.
        thin_fingerprint: ``True`` when the fingerprint was below the
            configured minimum and the distance was softened accordingly.
        status: The machine-readable guard outcome stamped on the draft
            (see :data:`VOICE_GUARD_STATUS_KEY`) — never silently empty.
    """

    body: str
    voice_distance: float
    findings: tuple[Finding, ...]
    thin_fingerprint: bool
    status: str

    def summary_line(self) -> str:
        """Return the stderr one-liner ``creek draft`` prints after composing.

        Stable wording is part of the contract — the walkthrough and the
        integration tests match on it. The status is spelled out in words
        (see :func:`status_in_words`) rather than printed as the raw
        frontmatter code, because the owner reads this line, not a parser.
        """
        count = len(self.findings)
        noun = "place" if count == 1 else "places"
        tail = "nothing worth a look" if count == 0 else f"{count} {noun} worth a look"
        return (
            f"voice check: {status_in_words(self.status)} — the draft sits "
            f"{self.voice_distance:.2f} from your usual voice, with {tail} "
            "(details in the frontmatter)"
        )

    def to_frontmatter(self) -> dict[str, object]:
        """Render the report as the frontmatter payload ``save_draft`` writes."""
        return build_voice_fidelity_frontmatter(
            voice_distance=self.voice_distance,
            findings=self.findings,
            status=self.status,
        )


def _finding_entry(finding: Finding) -> VoiceFindingEntry:
    """Convert a :class:`Finding` to its frontmatter-friendly mapping."""
    user_rate = finding.user_rate
    return VoiceFindingEntry(
        tell_id=finding.tell_id,
        category=finding.category,
        feature_key=finding.feature_key,
        line=finding.line,
        excerpt=finding.excerpt,
        draft_rate=round(finding.draft_rate, 4),
        user_rate=None if user_rate is None else round(user_rate, 4),
        direction=finding.direction,
        message=finding.message,
    )


def build_voice_fidelity_frontmatter(
    *,
    voice_distance: float | None,
    findings: Sequence[Finding],
    status: str | None = None,
) -> dict[str, object]:
    """Build the partial frontmatter payload for voice-fidelity fields.

    Single source of truth for how the guard's fields appear on disk.
    ``None`` distance and an empty findings sequence are skipped so a draft
    saved without the guard never grows misleading zero-value fields. The
    *status*, when given, is always recorded — a guarded draft never lacks a
    machine-readable outcome.

    Args:
        voice_distance: The final scalar distance, or ``None`` when the guard
            did not run.
        findings: The residual findings (empty sequence when none).
        status: The machine-readable guard outcome (see
            :data:`VOICE_GUARD_STATUS_KEY`), or ``None`` to omit.

    Returns:
        A dict carrying only the populated keys, for the caller to merge.
    """
    payload: dict[str, object] = {}
    if voice_distance is not None:
        payload[VOICE_DISTANCE_KEY] = round(voice_distance, 4)
    if findings:
        payload[VOICE_FINDINGS_KEY] = [_finding_entry(f) for f in findings]
    if status is not None:
        payload[VOICE_GUARD_STATUS_KEY] = status
    return payload


def run_voice_fidelity_guard(
    body: str,
    *,
    fingerprint: VoiceFingerprint,
    config: AIStyleConfig,
    context: str = "article",
) -> VoiceFidelityReport:
    """Sanitize *body* and measure it against the user's voice.

    The measurement is reported, never acted on: no distance, however high,
    changes the returned body beyond the sanitize step (#2162).

    Args:
        body: The composed draft body (frontmatter excluded).
        fingerprint: The user's voice fingerprint.
        config: The AI-style configuration (toggles, margins, weights).
        context: Scan context (``"article"`` or ``"comment"``).

    Returns:
        A :class:`VoiceFidelityReport` carrying the sanitized body, distance
        and findings. When the subsystem is disabled the body is returned
        untouched with a zero distance and no findings.
    """
    if not config.enabled:
        return VoiceFidelityReport(
            body=body,
            voice_distance=0.0,
            findings=(),
            thin_fingerprint=False,
            status="skipped:disabled",
        )
    sanitized = sanitize(body, fingerprint=fingerprint, config=config)
    report = scan(sanitized, fingerprint=fingerprint, config=config, context=context)
    return VoiceFidelityReport(
        body=sanitized,
        voice_distance=report.voice_distance,
        findings=tuple(report.findings),
        thin_fingerprint=report.thin_fingerprint,
        status=VOICE_GUARD_MEASURED,
    )
