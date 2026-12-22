"""Tests for the voice-fidelity guard (FEAT-040.9, report-only since #2162).

The guard sanitizes a composed draft and measures its distance from the
user's voice fingerprint. The AI-style tells are report-only measurements
(owner decision on #2162): the guard reports the distance and the residual
findings, and the measurement never rewrites, rejects or blocks the draft.
These tests pin that contract: whatever the distance, the body that comes out
is the sanitized body that went in, and the report says so in words.
"""

from __future__ import annotations

import inspect

from creek.config import AIStyleConfig
from creek.generate.ai_style import guard
from creek.generate.ai_style.guard import (
    VOICE_GUARD_MEASURED,
    VoiceFidelityReport,
    build_voice_fidelity_frontmatter,
    run_voice_fidelity_guard,
    status_in_words,
)
from creek.generate.ai_style.model import FeatureStat, VoiceFingerprint
from creek.generate.ai_style.sanitize_typography import sanitize

# A body dense with registry tells: transition openers, AI vocabulary,
# didactic disclaimers, significance puffery.
_TROPEY = (
    "Additionally, this delves into the rich tapestry of the subject. "
    "Moreover, it is important to note the vibrant and multifaceted nuances. "
    "Furthermore, the landscape stands as a testament to its significance."
)
# Plain prose with no tells.
_PLAIN = "The cat sat by the window. Rain fell on the roof. I made tea and read."


def _fingerprint(*, fragments: int = 20) -> VoiceFingerprint:
    """A non-thin fingerprint whose measured rates are all ~zero.

    With no AI-ish features in the user's own writing, any tell the draft
    over-uses diverges from the user, so the measurement has something to say.
    """
    return VoiceFingerprint(
        features={"em_dash_density": FeatureStat(rate=0.0, support=fragments)},
        fragment_count=fragments,
    )


def test_an_off_voice_draft_is_measured_and_kept() -> None:
    """A draft far over the ceiling is reported, never rewritten."""
    fingerprint = _fingerprint()
    config = AIStyleConfig(voice_distance_upper=0.001)
    report = run_voice_fidelity_guard(_TROPEY, fingerprint=fingerprint, config=config)
    assert report.voice_distance > config.voice_distance_upper
    assert report.findings
    assert report.status == VOICE_GUARD_MEASURED
    assert report.body == sanitize(_TROPEY, fingerprint=fingerprint, config=config)
    assert "tapestry" in report.body


def test_an_in_voice_draft_is_measured_the_same_way() -> None:
    """Distance does not change what the guard does, only what it reports."""
    report = run_voice_fidelity_guard(
        _PLAIN, fingerprint=_fingerprint(), config=AIStyleConfig()
    )
    assert report.voice_distance == 0.0
    assert report.findings == ()
    assert report.status == VOICE_GUARD_MEASURED
    assert report.body == _PLAIN


def test_the_guard_takes_no_rewriter() -> None:
    """No rewrite LLM, grounding veto or measure-only switch can be passed.

    The measurement has nothing to drive, so the signature offers nothing a
    caller could wire a tell-triggered rewrite through.
    """
    params = set(inspect.signature(run_voice_fidelity_guard).parameters)
    assert params == {"body", "fingerprint", "config", "context"}
    assert not hasattr(guard, "build_voice_rewrite_prompt")


def test_disabled_config_returns_body_unchanged() -> None:
    """When the subsystem is disabled the guard is a no-op."""
    report = run_voice_fidelity_guard(
        _TROPEY,
        fingerprint=_fingerprint(),
        config=AIStyleConfig(enabled=False),
    )
    assert report.body == _TROPEY
    assert report.voice_distance == 0.0
    assert report.findings == ()
    assert report.status == "skipped:disabled"


def test_summary_line_wording() -> None:
    """The stderr summary says the outcome in words and names the distance."""
    report = VoiceFidelityReport(
        body="x",
        voice_distance=0.22,
        findings=(),
        thin_fingerprint=False,
        status=VOICE_GUARD_MEASURED,
    )
    assert report.summary_line() == (
        "voice check: measured and reported, never used to change the draft — "
        "the draft sits 0.22 from your usual voice, with nothing worth a look "
        "(details in the frontmatter)"
    )


def test_summary_line_never_prints_a_raw_status_code() -> None:
    """Every documented status renders as words; no owner reads an enum."""
    for status in (
        VOICE_GUARD_MEASURED,
        "skipped:disabled",
        "skipped:no_fingerprint",
        "skipped:thin_fingerprint",
    ):
        line = VoiceFidelityReport(
            body="x",
            voice_distance=0.1,
            findings=(),
            thin_fingerprint=False,
            status=status,
        ).summary_line()
        # The raw code (``kind:reason``) never reaches the owner; only its
        # plain-words rendering does.
        if ":" in status:
            assert status not in line, line
        assert "_" not in line, line
        assert status_in_words(status) in line


def test_status_in_words_passes_unknown_codes_through() -> None:
    """An unmapped status is shown as-is rather than hidden behind a blank.

    Drafts saved before #2162 carry the retired rewrite-loop codes
    (``rewritten``, ``measured_only:*``); they are read back verbatim.
    """
    assert status_in_words("mystery:code") == "mystery:code"
    assert status_in_words("rewritten") == "rewritten"


def test_summary_line_counts_places_worth_a_look() -> None:
    """One finding reads as a single place; several pluralise."""
    report = run_voice_fidelity_guard(
        _TROPEY,
        fingerprint=_fingerprint(),
        config=AIStyleConfig(voice_distance_upper=0.001),
    )
    count = len(report.findings)
    assert count >= 1
    noun = "place" if count == 1 else "places"
    assert f"with {count} {noun} worth a look" in report.summary_line()


def test_frontmatter_stamps_distance_findings_and_status() -> None:
    """The report serialises voice_distance, per-finding entries and status."""
    report = run_voice_fidelity_guard(
        _TROPEY,
        fingerprint=_fingerprint(),
        config=AIStyleConfig(voice_distance_upper=0.001),
    )
    payload = report.to_frontmatter()
    assert isinstance(payload["voice_distance"], float)
    assert payload["voice_guard_status"] == VOICE_GUARD_MEASURED
    findings = payload.get("voice_findings")
    assert isinstance(findings, list)
    assert findings  # the tropey body produced at least one finding
    entry = findings[0]
    assert {"tell_id", "feature_key", "direction", "message"} <= set(entry)


def test_build_frontmatter_skips_empty() -> None:
    """A clean run with no distance/findings stamps nothing misleading."""
    assert build_voice_fidelity_frontmatter(voice_distance=None, findings=()) == {}
