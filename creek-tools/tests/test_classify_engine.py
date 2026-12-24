"""Tests for the vault-driven classification engine.

Covers the dispatch logic in :mod:`creek.classify.classify_engine`,
including manual-decision preservation, ``--force`` behaviour, the
high-confidence skip path, and error handling around bad fragment
files.
"""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import PropertyMock, patch

import frontmatter
import pytest

from creek.classify.classify_engine import (
    LLMProviderUnavailableError,
    _describe_llm_unavailability,
    run_classify,
)
from creek.classify.llm import LLMClassificationResult, LLMClassifier
from creek.config import CreekConfig
from creek.models import Fragment, FragmentSource, SourcePlatform
from tests.canned_model import CannedProvider, install_canned_provider
from tests.helpers import write_fragment_file as _write_fragment

if TYPE_CHECKING:
    from datetime import datetime, timedelta
    from pathlib import Path


@pytest.fixture(autouse=True)
def _canned_model(monkeypatch: pytest.MonkeyPatch) -> CannedProvider:
    """Classify with a canned model by default (#2157).

    The keyword ``rules`` method these tests once ran to exercise the engine's
    non-judgment paths (tiering, tags, manual preservation, provenance) was
    deleted; the canned provider answers the real prompt with one fixed
    verdict, so those paths run under the model they now always run under. A
    test that installs its own provider replaces this one.
    """
    return install_canned_provider(monkeypatch, CannedProvider())


@pytest.fixture(autouse=True)
def _force_llm_available() -> object:
    """Bypass the LLM-availability gate for engine tests by default.

    Most engine tests mock the LLM at the ``classify_with_reasoning``
    boundary and rely on the availability gate being open. Tests that
    exercise the unavailable path (issue #317) re-patch ``available``
    locally to return ``False``.
    """
    with patch.object(
        LLMClassifier,
        "available",
        new_callable=PropertyMock,
        return_value=True,
    ) as patched:
        yield patched


def test_run_classify_returns_zeroes_when_no_fragments_dir(tmp_path: Path) -> None:
    """Missing ``01-Fragments`` returns a zeroed summary, not an error."""
    summary = run_classify(
        vault_path=tmp_path / "vault",
        config=CreekConfig(),
        method="llm",
        force=False,
    )
    assert summary.total == 0
    assert summary.classified == 0


def test_run_classify_updates_fragments(tmp_path: Path) -> None:
    """A model classification stamps ``classification_method: llm``."""
    vault = tmp_path / "vault"
    fragment = Fragment(
        id="frag-aaaaaaaaaaaa",
        title="Power and dominance",
        source=FragmentSource(platform=SourcePlatform.MARKDOWN),
    )
    file = _write_fragment(
        vault=vault,
        fragment=fragment,
        body="Power dominance control conquest force aggression bold rage warrior",
    )

    summary = run_classify(
        vault_path=vault,
        config=CreekConfig(),
        method="llm",
        force=False,
    )

    assert summary.classified == 1
    assert summary.total == 1
    reloaded = frontmatter.load(str(file))
    assert reloaded["classification_method"] == "llm"


def test_classified_at_is_la_tz_aware(tmp_path: Path) -> None:
    """The ``classified_at`` frontmatter timestamp is LA-tz-aware (BUG-002).

    A naive implementation would call ``datetime.now()`` and silently
    record host-tz timestamps that fail to compare against the LA-tz
    timestamps elsewhere in the pipeline. Pin the contract.
    """
    from datetime import datetime

    vault = tmp_path / "vault"
    fragment = Fragment(
        id="frag-classifiedat",
        title="Power and dominance",
        source=FragmentSource(platform=SourcePlatform.MARKDOWN),
    )
    file = _write_fragment(
        vault=vault,
        fragment=fragment,
        body="Power dominance control conquest force aggression bold rage warrior",
    )

    run_classify(
        vault_path=vault,
        config=CreekConfig(),
        method="llm",
        force=False,
    )

    reloaded = frontmatter.load(str(file))
    classified_at = reloaded["classified_at"]
    assert isinstance(classified_at, str)
    parsed = datetime.fromisoformat(classified_at)
    assert parsed.tzinfo is not None
    assert parsed.utcoffset() == _la_offset_at(parsed)


def _la_offset_at(stamp: datetime) -> timedelta | None:
    """Return LA's UTC offset at the instant *stamp* names (#2053).

    ``ZoneInfo.utcoffset(stamp)`` reads only the wall time, so during the
    fall-back hour it resolves the ambiguous time to daylight time even when
    the stamp is standard time. Converting the instant itself is exact.
    """
    from zoneinfo import ZoneInfo

    return stamp.astimezone(ZoneInfo("America/Los_Angeles")).utcoffset()


@pytest.mark.parametrize(
    ("stamp", "expected_hours"),
    [
        ("2026-11-01T01:30:00-07:00", -7),  # fall-back hour, first pass (PDT)
        ("2026-11-01T01:30:00-08:00", -8),  # fall-back hour, second pass (PST)
        ("2026-03-08T03:30:00-07:00", -7),  # just after the spring-forward gap
        ("2026-03-08T01:30:00-08:00", -8),  # just before the spring-forward gap
    ],
)
def test_la_offset_is_read_from_the_instant_not_the_wall_time(
    stamp: str, expected_hours: int
) -> None:
    """A correctly stamped LA time matches LA's offset across DST edges (#2053)."""
    from datetime import datetime, timedelta

    parsed = datetime.fromisoformat(stamp)
    assert _la_offset_at(parsed) == timedelta(hours=expected_hours)
    assert parsed.utcoffset() == _la_offset_at(parsed)


def test_run_classify_preserves_manual_without_force(tmp_path: Path) -> None:
    """Manual decisions survive a classify pass."""
    vault = tmp_path / "vault"
    fragment = Fragment(
        id="frag-manual000000",
        title="Hand-tagged",
        source=FragmentSource(platform=SourcePlatform.MARKDOWN),
    )
    file = _write_fragment(
        vault=vault,
        fragment=fragment,
        body="body",
        method="manual",
    )

    summary = run_classify(
        vault_path=vault,
        config=CreekConfig(),
        method="llm",
        force=False,
    )

    assert summary.preserved_manual == 1
    assert summary.classified == 0
    reloaded = frontmatter.load(str(file))
    assert reloaded["classification_method"] == "manual"


def test_run_classify_force_overwrites_manual(tmp_path: Path) -> None:
    """``--force`` rewrites manual fragments."""
    vault = tmp_path / "vault"
    fragment = Fragment(
        id="frag-manual000001",
        title="Force me",
        source=FragmentSource(platform=SourcePlatform.MARKDOWN),
    )
    file = _write_fragment(
        vault=vault,
        fragment=fragment,
        body="body",
        method="manual",
    )

    summary = run_classify(
        vault_path=vault,
        config=CreekConfig(),
        method="llm",
        force=True,
    )

    assert summary.classified == 1
    reloaded = frontmatter.load(str(file))
    assert reloaded["classification_method"] == "llm"


def test_classify_summary_errors_is_an_immutable_tuple(tmp_path: Path) -> None:
    """``ClassifySummary`` is genuinely immutable, not just frozen.

    A ``frozen=True`` dataclass with a ``list`` field would let
    callers mutate the list in place — defeating the purpose of the
    annotation. Pin the contract: ``summary.errors`` is a tuple, and
    appending to it raises.
    """
    vault = tmp_path / "vault"
    fragment = Fragment(
        id="frag-immutable001",
        title="Immutable",
        source=FragmentSource(platform=SourcePlatform.MARKDOWN),
    )
    _write_fragment(vault=vault, fragment=fragment, body="body")

    summary = run_classify(
        vault_path=vault,
        config=CreekConfig(),
        method="llm",
        force=False,
    )

    assert isinstance(summary.errors, tuple)
    import pytest as _pytest

    with _pytest.raises(AttributeError):
        # Tuples have no ``append``; the call is the regression pin.
        summary.errors.append("oops")  # type: ignore[attr-defined]


def test_run_classify_skips_non_fragment_files(tmp_path: Path) -> None:
    """Files that parse as YAML but aren't fragments are silently skipped.

    The classify engine treats a missing/wrong ``type`` field as "not a
    Creek fragment, leave it alone" — these are not errors, they're
    arbitrary markdown that happens to share the directory. Such
    files must not appear in ``summary.total`` either, otherwise the
    "Classified N of M" CLI message becomes misleading.
    """
    vault = tmp_path / "vault"
    fragments_dir = vault / "01-Fragments" / "Notes"
    fragments_dir.mkdir(parents=True)
    bad = fragments_dir / "bad.md"
    bad.write_text("---\nnot: valid\n---\nplain", encoding="utf-8")

    summary = run_classify(
        vault_path=vault,
        config=CreekConfig(),
        method="llm",
        force=False,
    )
    assert summary.total == 0
    assert summary.classified == 0
    assert summary.errors == ()


def test_run_classify_unreadable_file_records_error(tmp_path: Path) -> None:
    """Files that fail to load surface on ``summary.errors``.

    Simulates an OSError at write time by patching ``_write_fragment``
    so that the file gets through validation and into the rewrite path,
    where the engine's ``except OSError`` branch records the failure.
    """
    vault = tmp_path / "vault"
    fragment = Fragment(
        id="frag-iofail000000",
        title="Power dominance bold rage warrior conquest",
        source=FragmentSource(platform=SourcePlatform.MARKDOWN),
    )
    _write_fragment(
        vault=vault,
        fragment=fragment,
        body="Power dominance control conquest force aggression bold rage warrior",
    )

    with patch(
        "creek.classify.classify_engine._write_fragment",
        side_effect=OSError("disk full"),
    ):
        summary = run_classify(
            vault_path=vault,
            config=CreekConfig(),
            method="llm",
            force=False,
        )

    assert summary.total == 1
    assert summary.classified == 0
    assert len(summary.errors) == 1
    assert "disk full" in summary.errors[0]


def test_run_classify_total_only_counts_creek_fragments(tmp_path: Path) -> None:
    """``total`` excludes arbitrary markdown notes that share the directory.

    A vault with 2 Creek fragments and 3 unrelated Obsidian notes
    must report ``total == 2`` — not 5. Counting non-fragments would
    surface as a misleading "Classified 2 of 5" CLI message.
    """
    vault = tmp_path / "vault"
    for i in range(2):
        _write_fragment(
            vault=vault,
            fragment=Fragment(
                id=f"frag-realfrag00{i:03d}",
                title=f"Real fragment {i}",
                source=FragmentSource(platform=SourcePlatform.MARKDOWN),
            ),
            body="Power dominance bold rage warrior conquest",
        )

    notes_dir = vault / "01-Fragments" / "Notes"
    for i in range(3):
        note = notes_dir / f"unrelated-{i}.md"
        # Plain Obsidian note — no ``type: fragment`` frontmatter.
        note.write_text(f"# Unrelated {i}\n\nJust a note.\n", encoding="utf-8")

    summary = run_classify(
        vault_path=vault,
        config=CreekConfig(),
        method="llm",
        force=False,
    )

    assert summary.total == 2
    assert summary.classified == 2


def test_run_classify_llm_invoked_for_low_confidence(tmp_path: Path) -> None:
    """The model classifier runs for a fragment with no classification."""
    vault = tmp_path / "vault"
    fragment = Fragment(
        id="frag-llmcall00000",
        title="not enough signal",
        source=FragmentSource(platform=SourcePlatform.MARKDOWN),
    )
    _write_fragment(
        vault=vault,
        fragment=fragment,
        body="ordinary content with no signal keywords at all",
    )

    config = CreekConfig()

    with patch(
        "creek.classify.classify_engine.LLMClassifier.classify_with_reasoning",
        side_effect=lambda f, content="": LLMClassificationResult(
            fragment=f,
            reasoning="",
        ),
    ) as mock_llm:
        run_classify(
            vault_path=vault,
            config=config,
            method="llm",
            force=False,
        )

    mock_llm.assert_called_once()


# ---- FEAT-017a: classification_reasoning tier-routing ----


_LONG_REASONING: str = (
    "I worked through this in detail. "
    "The frequency is clearly F3 because the operator is exercising "
    "authority over a decision. "
    + ("the same point repeated until we hit the cap. " * 20)
)


def _run_with_reasoning(
    vault: Path,
    fragment: Fragment,
    body: str,
    reasoning: str,
) -> None:
    """Seed *fragment* into *vault* and run the engine with a canned reasoning trace."""
    _write_fragment(vault=vault, fragment=fragment, body=body)
    config = CreekConfig()
    with patch(
        "creek.classify.classify_engine.LLMClassifier.classify_with_reasoning",
        side_effect=lambda f, content="": LLMClassificationResult(
            fragment=f,
            reasoning=reasoning,
        ),
    ):
        run_classify(
            vault_path=vault,
            config=config,
            method="llm",
            force=False,
        )


def test_open_tier_truncates_reasoning_into_frontmatter(tmp_path: Path) -> None:
    """An ``open``-tier fragment carries a truncated trace in its frontmatter."""
    import importlib

    from creek.models import PrivacyTier

    vault = tmp_path / "vault"
    frag = Fragment(
        id="frag-opentier001",
        title="open",
        source=FragmentSource(platform=SourcePlatform.MARKDOWN),
        privacy_tier=PrivacyTier.OPEN,
    )
    _run_with_reasoning(vault, frag, body="open content", reasoning=_LONG_REASONING)

    constants = importlib.import_module("creek.classify.constants")
    reloaded = frontmatter.load(
        str(vault / "01-Fragments" / "Notes" / "frag-opentier001.md"),
    )
    stored = reloaded[constants.CLASSIFICATION_REASONING_KEY]
    assert isinstance(stored, str)
    assert stored.endswith("…")
    assert len(stored) == constants.CLASSIFICATION_REASONING_MAX_CHARS


def test_personal_tier_truncates_reasoning_into_frontmatter(tmp_path: Path) -> None:
    """A ``personal``-tier fragment also gets the truncated trace in frontmatter."""
    import importlib

    from creek.models import PrivacyTier

    vault = tmp_path / "vault"
    frag = Fragment(
        id="frag-personal001",
        title="personal",
        source=FragmentSource(platform=SourcePlatform.MARKDOWN),
        privacy_tier=PrivacyTier.PERSONAL,
    )
    _run_with_reasoning(vault, frag, body="personal content", reasoning=_LONG_REASONING)

    constants = importlib.import_module("creek.classify.constants")
    reloaded = frontmatter.load(
        str(vault / "01-Fragments" / "Notes" / "frag-personal001.md"),
    )
    stored = reloaded[constants.CLASSIFICATION_REASONING_KEY]
    assert isinstance(stored, str)
    assert stored
    assert len(stored) <= constants.CLASSIFICATION_REASONING_MAX_CHARS


def test_intimate_tier_writes_full_trace_to_log_not_frontmatter(
    tmp_path: Path,
) -> None:
    """An ``intimate``-tier fragment's full trace lives in the log file only."""
    import json as _json

    from creek.classify.constants import (
        CLASSIFICATION_REASONING_KEY,
        CLASSIFY_TRACE_LOG_FILENAME,
    )
    from creek.models import PrivacyTier

    vault = tmp_path / "vault"
    frag = Fragment(
        id="frag-intimate001",
        title="intimate",
        source=FragmentSource(platform=SourcePlatform.MARKDOWN),
        privacy_tier=PrivacyTier.INTIMATE,
    )
    _run_with_reasoning(vault, frag, body="intimate content", reasoning=_LONG_REASONING)

    reloaded = frontmatter.load(
        str(vault / "01-Fragments" / "Notes" / "frag-intimate001.md"),
    )
    # Frontmatter MUST NOT carry the reasoning for intimate-tier fragments.
    assert CLASSIFICATION_REASONING_KEY not in reloaded.metadata

    # Full trace lives in the gitignorable trace log.
    log_path = vault / "00-Creek-Meta" / "Processing-Log" / CLASSIFY_TRACE_LOG_FILENAME
    assert log_path.exists()
    records = [
        _json.loads(line)
        for line in log_path.read_text(encoding="utf-8").splitlines()
        if line
    ]
    assert len(records) == 1
    assert records[0]["id"] == frag.id
    assert records[0]["tier"] == "intimate"
    assert records[0]["reasoning"] == _LONG_REASONING


def test_an_unrecognised_tier_routes_the_trace_to_the_log_not_frontmatter(
    tmp_path: Path,
) -> None:
    """A tier the enum does not know must route like ``intimate`` (#1489).

    Exercised directly against :func:`_route_reasoning` rather than
    through ``run_classify``: an unrecognised tier never survives
    ``Fragment.model_validate``, so a fragment file carrying one is
    dropped by the vault reader and could never reach the engine. The
    unit call is the only way to observe this branch.

    Reading the raw model attribute returns the LLM reasoning preamble
    for direct embedding in vault frontmatter; the canonical reader
    fails closed and sends it to the gitignored trace log instead.
    """
    import json as _json

    from creek.classify.classify_engine import _route_reasoning

    trace_log = tmp_path / "trace.jsonl"
    frag = Fragment.model_construct(
        id="frag-bogustier01",
        title="hand edited",
        source=FragmentSource(platform=SourcePlatform.MARKDOWN),
        privacy_tier="super-secret",
    )

    stored = _route_reasoning(
        fragment=frag,
        reasoning=_LONG_REASONING,
        method="llm",
        trace_log_path=trace_log,
    )

    assert stored == ""
    records = [
        _json.loads(line)
        for line in trace_log.read_text(encoding="utf-8").splitlines()
        if line
    ]
    assert len(records) == 1
    assert records[0]["reasoning"] == _LONG_REASONING


def test_short_reasoning_is_persisted_verbatim(tmp_path: Path) -> None:
    """A trace shorter than the cap is stored without truncation marker."""
    from creek.classify.constants import CLASSIFICATION_REASONING_KEY
    from creek.models import PrivacyTier

    vault = tmp_path / "vault"
    frag = Fragment(
        id="frag-shortreas01",
        title="short",
        source=FragmentSource(platform=SourcePlatform.MARKDOWN),
        privacy_tier=PrivacyTier.OPEN,
    )
    short = "Brief reasoning."
    _run_with_reasoning(vault, frag, body="content", reasoning=short)

    reloaded = frontmatter.load(
        str(vault / "01-Fragments" / "Notes" / "frag-shortreas01.md"),
    )
    assert reloaded[CLASSIFICATION_REASONING_KEY] == short


def test_a_verdict_with_no_reasoning_persists_none(tmp_path: Path) -> None:
    """A model answer with no reasoning preamble writes no reasoning field."""
    from creek.classify.constants import CLASSIFICATION_REASONING_KEY

    vault = tmp_path / "vault"
    frag = Fragment(
        id="frag-rulesreas01",
        title="rules-only",
        source=FragmentSource(platform=SourcePlatform.MARKDOWN),
    )
    _write_fragment(
        vault=vault,
        fragment=frag,
        body="power dominance bold rage warrior",
    )
    run_classify(
        vault_path=vault,
        config=CreekConfig(),
        method="llm",
        force=False,
    )
    reloaded = frontmatter.load(
        str(vault / "01-Fragments" / "Notes" / "frag-rulesreas01.md"),
    )
    assert CLASSIFICATION_REASONING_KEY not in reloaded.metadata


# ---- Issue #321: preserved counter splits manual vs prior-LLM ----


def test_preserved_manual_counts_only_genuinely_manual_fragments(
    tmp_path: Path,
) -> None:
    """``preserved_manual`` reflects only ``classification_method: manual``.

    Issue #321: prior to the fix, a fragment stamped by a partial LLM
    run inflated ``preserved_manual``, causing the CLI to report "N
    manual preserved" even though no human had ever touched the file.
    Pin the contract: the field name must match the data.
    """
    vault = tmp_path / "vault"
    manual_frag = Fragment(
        id="frag-trulymanual0",
        title="Hand-tagged",
        source=FragmentSource(platform=SourcePlatform.MARKDOWN),
    )
    _write_fragment(
        vault=vault,
        fragment=manual_frag,
        body="body",
        method="manual",
    )
    llm_frag = Fragment(
        id="frag-priorllm0001",
        title="Prior LLM run",
        source=FragmentSource(platform=SourcePlatform.MARKDOWN),
    )
    _write_fragment(
        vault=vault,
        fragment=llm_frag,
        body="body",
        method="llm",
    )

    summary = run_classify(
        vault_path=vault,
        config=CreekConfig(),
        method="llm",
        force=False,
    )

    assert summary.preserved_manual == 1
    assert summary.preserved_llm == 1
    assert summary.classified == 0


def test_preserved_llm_counts_only_prior_llm_runs(tmp_path: Path) -> None:
    """``preserved_llm`` counts fragments preserved by the OPS-001 resume path.

    A fragment carrying ``classification_method: llm`` from a previous
    (possibly partial) run must be tallied separately from manual
    decisions so the CLI message can distinguish the two.
    """
    vault = tmp_path / "vault"
    frag = Fragment(
        id="frag-priorllm0002",
        title="Prior LLM only",
        source=FragmentSource(platform=SourcePlatform.MARKDOWN),
    )
    _write_fragment(
        vault=vault,
        fragment=frag,
        body="body",
        method="llm",
    )

    summary = run_classify(
        vault_path=vault,
        config=CreekConfig(),
        method="llm",
        force=False,
    )

    assert summary.preserved_manual == 0
    assert summary.preserved_llm == 1
    assert summary.classified == 0


# ---- Issue #319: wavelength round-trips end-to-end through --method llm ----


_WAVELENGTH_FULL_YAML: str = """\
frequency:
  primary: F3
  secondary: []
wavelength:
  phase: peaking
  mode: express
  orientation: do
  dosage: medicine
  color: red
  descriptor: Power-With
voice:
  voice_register: prophetic
  confidence: settled
confidence_scores:
  mode: 0.9
  orientation: 0.9
  dosage: 0.9
"""
"""Reference LLM response covering every Wavelength sub-field.

Lives next to its consumer so a regression in the prompt/parser
contract is visible alongside the round-trip assertion that catches
it, rather than buried in a fixtures directory.
"""


def test_run_classify_llm_persists_all_wavelength_fields(tmp_path: Path) -> None:
    """Issue #319: wavelength.color and wavelength.descriptor reach disk.

    Reproduces the user-visible bug end-to-end with a mocked LLM
    response: a fragment classified via ``--method llm`` must persist
    ``color`` and ``descriptor`` to its frontmatter, not just the
    historical four-field subset (phase / mode / orientation / dosage).
    Asserts on the on-disk YAML — not the in-memory ``Fragment`` —
    because that is what the user inspects after the run.
    """
    from creek.classify.llm import LLMClassifier

    vault = tmp_path / "vault"
    fragment = Fragment(
        id="frag-wavefull001",
        title="exuberant declaration",
        source=FragmentSource(platform=SourcePlatform.MARKDOWN),
    )
    _write_fragment(
        vault=vault,
        fragment=fragment,
        body="ordinary content with no rule-classifier signal keywords",
    )

    config = CreekConfig()

    with (
        patch.object(LLMClassifier, "_check_availability", return_value=True),
        patch.object(LLMClassifier, "_invoke_llm", return_value=_WAVELENGTH_FULL_YAML),
    ):
        summary = run_classify(
            vault_path=vault,
            config=config,
            method="llm",
            force=False,
        )

    assert summary.classified == 1
    reloaded = frontmatter.load(
        str(vault / "01-Fragments" / "Notes" / "frag-wavefull001.md"),
    )
    wavelength = reloaded["wavelength"]
    assert isinstance(wavelength, dict)
    assert wavelength["phase"] == "peaking"
    assert wavelength["mode"] == "express"
    assert wavelength["orientation"] == "do"
    assert wavelength["dosage"] == "medicine"
    assert wavelength["color"] == "red"
    assert wavelength["descriptor"] == "Power-With"


# ---- Issue #318: YAML ``classification.reatomize: true`` is honored --------


_MULTI_PARAGRAPH_BODY: str = (
    "First paragraph carries some loose musing about ordinary subject matter.\n"
    "\n"
    "Second paragraph shifts register entirely and pulls in another thread.\n"
    "\n"
    "Third paragraph closes with yet another distinct slice of content."
)
"""Body wide enough that the FEAT-021 splitter produces multiple children.

The ``document``-level splitter cascades to paragraph chunks when no
headings exist, so three blank-line-separated paragraphs guarantee
three child fragments are produced.
"""


def test_run_classify_honors_yaml_reatomize_default(tmp_path: Path) -> None:
    """``classification.reatomize: true`` fires FEAT-023 without ``--reatomize``.

    Regression test for issue #318: setting the YAML default for
    ``classification.reatomize`` previously had no effect — only the
    ``--reatomize`` CLI flag fired the splitter. The wire-up lives in
    the engine, so YAML and CLI now reach the same code path.
    """
    vault = tmp_path / "vault"
    parent = Fragment(
        id="frag-yamlreatm01",
        title="document needing zoom-in",
        source=FragmentSource(platform=SourcePlatform.MARKDOWN),
    )
    _write_fragment(vault=vault, fragment=parent, body=_MULTI_PARAGRAPH_BODY)

    config = CreekConfig()
    # The smoking gun: only the YAML default is on. No CLI flag involved.
    config.classification.reatomize = True
    # Force the LLM path even on the (already short) rule result so the
    # mocked LLM low-confidence return value drives the orchestrator.

    with patch(
        "creek.classify.classify_engine.LLMClassifier.classify_with_reasoning",
        side_effect=lambda f, content="": LLMClassificationResult(
            fragment=f,
            reasoning="",
        ),
    ):
        summary = run_classify(
            vault_path=vault,
            config=config,
            method="llm",
            force=False,
        )

    # The root fragment is still counted as classified.
    assert summary.total == 1
    assert summary.classified == 1

    # The splitter produced child fragment files with the parent ID set.
    notes_dir = vault / "01-Fragments" / "Notes"
    children = [
        frontmatter.load(str(p))
        for p in notes_dir.glob("*.md")
        if p.name != "frag-yamlreatm01.md"
    ]
    assert children, "FEAT-023 splitter did not write any child fragments"
    assert all(child.metadata.get("parent_id") == parent.id for child in children)


def test_run_classify_skips_reatomize_when_yaml_disables_it(tmp_path: Path) -> None:
    """The default (``reatomize: false``) keeps the engine on the single-pass path."""
    vault = tmp_path / "vault"
    parent = Fragment(
        id="frag-noreatm0001",
        title="document staying whole",
        source=FragmentSource(platform=SourcePlatform.MARKDOWN),
    )
    _write_fragment(vault=vault, fragment=parent, body=_MULTI_PARAGRAPH_BODY)

    config = CreekConfig()
    # Defaults: reatomize is False. Force LLM path; mock low-confidence return.

    with patch(
        "creek.classify.classify_engine.LLMClassifier.classify_with_reasoning",
        side_effect=lambda f, content="": LLMClassificationResult(
            fragment=f,
            reasoning="",
        ),
    ):
        run_classify(
            vault_path=vault,
            config=config,
            method="llm",
            force=False,
        )

    notes_dir = vault / "01-Fragments" / "Notes"
    # No new files: the single original fragment file is the only output.
    assert sorted(p.name for p in notes_dir.glob("*.md")) == [
        "frag-noreatm0001.md",
    ]


def test_run_classify_reatomize_invokes_orchestrator(tmp_path: Path) -> None:
    """When YAML enables reatomize, ``classify_reatomize`` is invoked, not bypassed.

    This pins the wire-up at the call-site level so a future refactor
    that satisfies the "children on disk" assertion via a different
    code path still has to go through the FEAT-023 orchestrator (or
    explicitly reroute this test).
    """
    vault = tmp_path / "vault"
    parent = Fragment(
        id="frag-orchcall001",
        title="check orchestrator",
        source=FragmentSource(platform=SourcePlatform.MARKDOWN),
    )
    _write_fragment(vault=vault, fragment=parent, body=_MULTI_PARAGRAPH_BODY)

    config = CreekConfig()
    config.classification.reatomize = True

    with (
        patch(
            "creek.classify.classify_engine.LLMClassifier.classify_with_reasoning",
            side_effect=lambda f, content="": LLMClassificationResult(
                fragment=f,
                reasoning="",
            ),
        ),
        patch(
            "creek.classify.classify_engine.classify_reatomize",
            wraps=__import__(
                "creek.classify.reatomize",
                fromlist=["classify_reatomize"],
            ).classify_reatomize,
        ) as spy,
    ):
        run_classify(
            vault_path=vault,
            config=config,
            method="llm",
            force=False,
        )

    spy.assert_called()


def test_reatomize_writes_no_children_for_a_weak_chat_document(
    tmp_path: Path,
) -> None:
    """A weak chat-source ``document`` yields no child files, before or after #1342.

    This test is GREEN before and after the FEAT-022 retirement. It exists
    to prove the retirement changed nothing observable.

    A Discord-sourced ``document`` at low confidence is the one input that
    ever reached the zoom-out branch of :func:`classify_reatomize`. Before
    #1342 the orchestrator answered ``aggregate``, discovered it had no
    siblings, and returned a childless leaf; after #1342 it answers
    ``none`` and returns a childless leaf. Only the ``stop_reason`` string
    differs — the tree shape, and therefore the vault on disk, is
    identical.

    The body is deliberately the same multi-paragraph text the zoom-in
    tests use, so the splitter *would* emit three children if the
    heuristic routed this fragment to ``split``. A "simplification" of the
    retirement that dropped the chat-source branch and let everything fall
    through to the splitter would turn this test red — which is the point.

    The orchestrator spy keeps the assertion honest: without it the empty
    result would also be satisfied by re-atomization never running at all.

    The LLM is mocked to return an unclassified fragment, which is what
    makes the root weak.
    """
    vault = tmp_path / "vault"
    parent = Fragment(
        id="frag-chatdoc0001",
        title="a chat message that will not classify",
        source=FragmentSource(platform=SourcePlatform.DISCORD),
    )
    _write_fragment(vault=vault, fragment=parent, body=_MULTI_PARAGRAPH_BODY)

    config = CreekConfig()
    config.classification.reatomize = True

    with (
        patch(
            "creek.classify.classify_engine.LLMClassifier.classify_with_reasoning",
            side_effect=lambda f, content="": LLMClassificationResult(
                fragment=f,
                reasoning="",
            ),
        ),
        patch(
            "creek.classify.classify_engine.classify_reatomize",
            wraps=__import__(
                "creek.classify.reatomize",
                fromlist=["classify_reatomize"],
            ).classify_reatomize,
        ) as spy,
    ):
        run_classify(
            vault_path=vault,
            config=config,
            method="llm",
            force=False,
        )

    spy.assert_called()
    fragments_root = vault / "01-Fragments"
    written = sorted(
        p.relative_to(vault).as_posix() for p in fragments_root.rglob("*.md")
    )
    assert written == ["01-Fragments/Notes/frag-chatdoc0001.md"]


# ---- --method llm fails loudly when the provider is unavailable ----


def test_run_classify_llm_unavailable_raises_before_processing(
    tmp_path: Path,
) -> None:
    """``--method llm`` raises when the provider is unavailable.

    Symptom from the bug report: when the Anthropic provider is
    configured but ``CREEK_ANTHROPIC_CONSENT`` is unset, the engine
    iterated over every fragment, the LLM short-circuited to "return
    unchanged", and the summary lied that "Classified N of N"
    succeeded. Worse, the process exited 0 — a shell pipeline reading
    the exit code saw a clean success.

    Fix contract: when the engine is asked for ``--method llm`` and the
    classifier reports ``available is False``, it raises
    :class:`LLMProviderUnavailableError` **before** rewriting any
    fragments. The CLI translates this to a non-zero exit.
    """
    vault = tmp_path / "vault"
    fragment = Fragment(
        id="frag-llmunavail01",
        title="placeholder",
        source=FragmentSource(platform=SourcePlatform.MARKDOWN),
    )
    file = _write_fragment(
        vault=vault,
        fragment=fragment,
        body="ordinary content with no signal keywords at all",
    )
    original_text = file.read_text(encoding="utf-8")

    with (
        patch.object(
            LLMClassifier,
            "available",
            new_callable=PropertyMock,
            return_value=False,
        ),
        pytest.raises(LLMProviderUnavailableError),
    ):
        run_classify(
            vault_path=vault,
            config=CreekConfig(),
            method="llm",
            force=False,
        )

    # No classification is written when the LLM never actually ran: no
    # spurious ``classification_method: llm`` stamp, no verdict. Since #2156
    # the refusal still runs the escalate-only tier pass, so the untiered
    # fragment's tier fields — and nothing else — may change.
    import frontmatter

    before = frontmatter.loads(original_text)
    after = frontmatter.load(str(file))
    assert after.content == before.content
    assert "classification_method" not in after.metadata
    changed = {
        key
        for key in set(before.metadata) | set(after.metadata)
        if before.metadata.get(key) != after.metadata.get(key)
    }
    assert changed <= {"privacy_tier", "voice_proxy_eligible"}


def test_run_classify_llm_unavailable_message_names_provider(
    tmp_path: Path,
) -> None:
    """The unavailable error mentions the configured provider name.

    A first-time user staring at ``creek classify --method llm`` failing
    needs to know which provider Creek tried to reach so they can fix
    the right environment variable. Pin the provider name into the
    error message.
    """
    vault = tmp_path / "vault"
    fragment = Fragment(
        id="frag-llmunavail02",
        title="placeholder",
        source=FragmentSource(platform=SourcePlatform.MARKDOWN),
    )
    _write_fragment(
        vault=vault,
        fragment=fragment,
        body="content",
    )
    config = CreekConfig()
    config.llm.default.provider = "anthropic"

    with (
        patch.object(
            LLMClassifier,
            "available",
            new_callable=PropertyMock,
            return_value=False,
        ),
        pytest.raises(LLMProviderUnavailableError, match="anthropic"),
    ):
        run_classify(
            vault_path=vault,
            config=config,
            method="llm",
            force=False,
        )


def test_run_classify_llm_unavailable_skips_progress_dir_writes(
    tmp_path: Path,
) -> None:
    """The progress log file is not created when the LLM never runs.

    A non-zero-exit failure path should leave the vault clean: no
    bookkeeping artefacts that suggest a partial run. The progress
    directory (00-Creek-Meta/Processing-Log) gets created up-front, but
    the ``llm-progress.jsonl`` file inside it should never appear when
    the LLM never executes.
    """
    vault = tmp_path / "vault"
    fragment = Fragment(
        id="frag-llmunavail03",
        title="placeholder",
        source=FragmentSource(platform=SourcePlatform.MARKDOWN),
    )
    _write_fragment(
        vault=vault,
        fragment=fragment,
        body="content",
    )

    with (
        patch.object(
            LLMClassifier,
            "available",
            new_callable=PropertyMock,
            return_value=False,
        ),
        pytest.raises(LLMProviderUnavailableError),
    ):
        run_classify(
            vault_path=vault,
            config=CreekConfig(),
            method="llm",
            force=False,
        )

    progress_file = vault / "00-Creek-Meta" / "Processing-Log" / "llm-progress.jsonl"
    assert not progress_file.exists()


# ---- _describe_llm_unavailability: per-provider remediation hint ----


def test_describe_llm_unavailability_anthropic_mentions_api_key_and_consent() -> None:
    """The Anthropic hint names both env vars the operator must set.

    Pinning both names so a search for either ``ANTHROPIC_API_KEY`` or
    ``CREEK_ANTHROPIC_CONSENT`` in the codebase keeps surfacing the
    user-facing remediation copy. If a future refactor splits these into
    separate sentences the test still passes; if either disappears the
    test fails loudly.
    """
    message = _describe_llm_unavailability("anthropic")
    assert "ANTHROPIC_API_KEY" in message
    assert "CREEK_ANTHROPIC_CONSENT" in message


def test_describe_llm_unavailability_ollama_mentions_daemon_and_url() -> None:
    """The Ollama hint points at the local daemon and the config URL key.

    Ollama failures are local-process failures (daemon not running, wrong
    port), so the remediation has to direct the operator at the daemon
    and the ``llm.url`` setting that controls where Creek looks for it.
    """
    message = _describe_llm_unavailability("ollama")
    assert "Ollama" in message or "ollama" in message
    assert "llm.url" in message


def test_describe_llm_unavailability_unknown_provider_falls_back_to_generic() -> None:
    """Unknown providers get a generic ``creek_config.yaml`` pointer.

    Pins the fallback branch so adding a third provider to
    ``orchestrator.py`` without updating this helper does not silently
    swallow the operator-facing remediation hint — instead they get the
    generic message until the helper is taught about the new provider.
    """
    message = _describe_llm_unavailability("vertex")
    assert "creek_config.yaml" in message
    # The generic branch must NOT leak provider-specific env-var names
    # that would be misleading for the unknown provider.
    assert "ANTHROPIC_API_KEY" not in message
    assert "Ollama" not in message


def test_run_classify_refuses_the_deleted_rules_method(tmp_path: Path) -> None:
    """``rules`` is gone (#2157): refused before the vault is touched."""
    vault = tmp_path / "vault"
    file = _write_fragment(
        vault=vault,
        fragment=Fragment(
            id="frag-rulesonly001",
            title="rules only",
            source=FragmentSource(platform=SourcePlatform.MARKDOWN),
        ),
        body="power dominance bold rage warrior conquest",
    )
    before = file.read_bytes()

    with pytest.raises(ValueError, match="unknown classify method 'rules'"):
        run_classify(
            vault_path=vault, config=CreekConfig(), method="rules", force=False
        )

    assert file.read_bytes() == before


# ---- Issue #876: `creek classify` assigns a real privacy tier ---------------
#
# Every fragment leaves a classify run with a real tier. The tier is the
# owner's: a run fills in a missing one with `personal`, before the per-tier
# router picks a provider, and never changes one that is on record. Until
# 2026-12-23 a run also raised tiers from the platform, a word list and the
# model's reading of the voice; the fixtures below keep those shapes on purpose.
#
# TEST-DESIGN RULE for every vault-level test below: ``Path.rglob`` does not
# sort — it returns ``os.scandir`` order, which is hash-ordered on APFS. So we
# always build >= 3 fragments with DISTINCT expected tiers, read the results
# back off disk, and assert an explicit ``{fragment_id: tier}`` mapping. Never
# assert on "the first file" and never index into rglob output: a positional
# assertion can false-green against the live bug (this nearly shipped in #847).

_TIER_NEUTRAL_BODY = "a plain note about the walk to the shops and the weather"
"""A body that says nothing about how private it is."""


def _tier_map(vault: Path) -> dict[str, str]:
    """Return ``{fragment_id: privacy_tier}`` read back off disk.

    Reads EVERY markdown file under ``01-Fragments`` (recursively) rather
    than a positional slice of ``rglob`` output, so the assertion is
    independent of filesystem iteration order.
    """
    out: dict[str, str] = {}
    for path in (vault / "01-Fragments").rglob("*.md"):
        meta = frontmatter.load(str(path)).metadata
        if meta.get("type") != "fragment":
            continue
        out[str(meta["id"])] = str(meta.get("privacy_tier", "<absent>"))
    return out


def _seed_tier_corpus(vault: Path) -> None:
    """Seed five untiered fragments a run once tiered three different ways.

    A journal entry, a recovery note, a Discord channel, a Discord DM and a
    published essay.
    """
    from creek.models import Authorship

    _write_fragment(
        vault=vault,
        fragment=Fragment(
            id="frag-tier-journal",
            title="Morning pages",
            source=FragmentSource(
                platform=SourcePlatform.JOURNAL,
                author=Authorship.SELF,
            ),
        ),
        body=_TIER_NEUTRAL_BODY,
    )
    _write_fragment(
        vault=vault,
        fragment=Fragment(
            id="frag-tier-recovry",
            title="Ninety days",
            source=FragmentSource(
                platform=SourcePlatform.MARKDOWN,
                author=Authorship.SELF,
            ),
        ),
        body="ninety days of sobriety today and the walk felt shorter",
    )
    _write_fragment(
        vault=vault,
        fragment=Fragment(
            id="frag-tier-general",
            title="Build notes",
            source=FragmentSource(
                platform=SourcePlatform.DISCORD,
                author=Authorship.SELF,
                channel="#general",
            ),
        ),
        body=_TIER_NEUTRAL_BODY,
    )
    _write_fragment(
        vault=vault,
        fragment=Fragment(
            id="frag-tier-dm0001",
            title="Scheduling",
            source=FragmentSource(
                platform=SourcePlatform.DISCORD,
                author=Authorship.SELF,
                channel="dm",
            ),
        ),
        body=_TIER_NEUTRAL_BODY,
    )
    _write_fragment(
        vault=vault,
        fragment=Fragment(
            id="frag-tier-essay01",
            title="On public transit",
            source=FragmentSource(
                platform=SourcePlatform.ESSAY,
                author=Authorship.SELF,
            ),
        ),
        body=_TIER_NEUTRAL_BODY,
    )


_EXPECTED_TIER_MAP = {
    "frag-tier-journal": "personal",
    "frag-tier-recovry": "personal",
    "frag-tier-general": "personal",
    "frag-tier-dm0001": "personal",
    "frag-tier-essay01": "personal",
}
"""The id to tier map a run over ``_seed_tier_corpus`` must produce."""


def test_run_classify_files_every_untiered_fragment_as_personal(
    tmp_path: Path,
) -> None:
    """Neither the source nor the words decide how private a fragment is.

    Read back off disk. Before #876 every value in this map was
    ``unclassified``, and until 2026-12-23 it held three different tiers.
    """
    vault = tmp_path / "vault"
    _seed_tier_corpus(vault)

    summary = run_classify(
        vault_path=vault,
        config=CreekConfig(),
        method="llm",
        force=False,
    )

    assert _tier_map(vault) == _EXPECTED_TIER_MAP
    assert summary.privacy_tiers_assigned == 5


def test_run_classify_never_persists_unclassified_tier(tmp_path: Path) -> None:
    """No file under ``01-Fragments`` retains ``privacy_tier: unclassified``.

    The #934 pin, still load-bearing after #961 — in the opposite direction.
    ``creek.classify.privacy_filter.fragment_tier`` and
    ``creek_mcp.tools.reflect._fragment_tier`` fail closed to INTIMATE only
    when the ``privacy_tier`` key is **absent**. An *explicit*
    ``unclassified`` used to be admitted at every ceiling, which made a vault
    full of them the whole private corpus exposed at the open tier. #961
    re-ranked it with ``personal``, so the exposure is gone and the cost
    landed on the other side: an explicitly-unclassified vault is now
    *unreadable* to an ``open``-ceiling MCP caller and is summarised out of
    the CLI generation flows. Either way the engine's invariant is stronger
    than "eventually classify" — never writing ``unclassified`` back to disk
    is what keeps a classified vault usable rather than uniformly walled off.

    The corpus deliberately includes one fragment written through the raw
    frontmatter path so its ``privacy_tier`` key is genuinely **missing**,
    not merely defaulted — that file must come out of the run with a real
    tier too.
    """
    from tests.helpers import write_raw_fragment_file

    vault = tmp_path / "vault"
    _seed_tier_corpus(vault)
    write_raw_fragment_file(
        vault,
        "01-Fragments/Notes",
        "frag-tier-nokey01",
        "No tier key at all",
        body=_TIER_NEUTRAL_BODY,
        platform="journal",
        author="self",
        privacy_tier=None,  # the key must be genuinely ABSENT, not defaulted
    )
    # Precondition: the key really is absent before the run, otherwise this
    # test would silently degrade into a duplicate of the AC-2 mapping test.
    raw_before = frontmatter.load(
        str(vault / "01-Fragments" / "Notes" / "frag-tier-nokey01.md"),
    ).metadata
    assert "privacy_tier" not in raw_before

    run_classify(
        vault_path=vault,
        config=CreekConfig(),
        method="llm",
        force=False,
    )

    tiers = _tier_map(vault)
    assert len(tiers) == 6
    assert "unclassified" not in tiers.values()
    assert "<absent>" not in tiers.values()
    assert tiers["frag-tier-nokey01"] == "personal"


def test_preserved_llm_and_manual_fragments_still_get_a_tier(
    tmp_path: Path,
) -> None:
    """Preserved fragments get a tier without ``--force``, and nothing else moves.

    The 35k demo-vault shape: every fragment already carries
    ``classification_method: llm`` or ``manual``, so the OPS-001 /
    issue-#321 short-circuit skips them and — before this fix — they could
    never acquire a tier at all. The tier pass therefore runs ABOVE that
    short-circuit and persists through a narrow tier-only writer that
    touches ONLY ``privacy_tier`` (and the derived
    ``voice_proxy_eligible``): the classification provenance and the body
    must come out byte-identical, and the preserved counters must not move.
    """
    from creek.models import Authorship

    vault = tmp_path / "vault"
    stamps: dict[str, object] = {
        "classified_at": "2020-01-01T00:00:00-08:00",
        "classification_reasoning": "a trace from the prior paid run",
        "classification_provider": "ollama",
    }
    llm_path = _write_fragment(
        vault=vault,
        fragment=Fragment(
            id="frag-presrv-llm01",
            title="Morning pages",
            source=FragmentSource(
                platform=SourcePlatform.JOURNAL,
                author=Authorship.SELF,
            ),
        ),
        body=_TIER_NEUTRAL_BODY,
        method="llm",
        extras=dict(stamps),
    )
    manual_path = _write_fragment(
        vault=vault,
        fragment=Fragment(
            id="frag-presrv-man01",
            title="On public transit",
            source=FragmentSource(
                platform=SourcePlatform.ESSAY,
                author=Authorship.SELF,
            ),
        ),
        body=_TIER_NEUTRAL_BODY,
        method="manual",
        extras=dict(stamps),
    )
    before = {path: frontmatter.load(str(path)) for path in (llm_path, manual_path)}

    summary = run_classify(
        vault_path=vault,
        config=CreekConfig(),
        method="llm",
        force=False,
    )

    # The tiers actually landed, read back off disk.
    assert _tier_map(vault) == {
        "frag-presrv-llm01": "personal",
        "frag-presrv-man01": "personal",
    }
    assert summary.privacy_tiers_assigned == 2

    # …and the preserved short-circuit still preserved everything else.
    assert summary.preserved_llm == 1
    assert summary.preserved_manual == 1
    for path, original in before.items():
        after = frontmatter.load(str(path))
        assert after.content == original.content, f"body rewritten for {path.name}"
        for key in (
            "classification_method",
            "classified_at",
            "classification_reasoning",
            "classification_provider",
        ):
            assert after.metadata[key] == original.metadata[key], (
                f"{key} rewritten for {path.name}"
            )

    # ``voice_proxy_eligible`` is derived from the tier (BUG-009), so the
    # tier-only write must carry it along or the two fall out of sync.
    assert frontmatter.load(str(llm_path)).metadata["voice_proxy_eligible"] is True
    assert frontmatter.load(str(manual_path)).metadata["voice_proxy_eligible"] is True


def test_router_sees_the_real_tier_on_first_classification(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The owner's Intimate mark keeps a fragment off the cloud (#666, ADR-0003).

    The router reads the tier to pick a provider, so the tier has to be
    settled before ``tier_classifiers.for_tier(...)``. Two journal entries,
    alike but for the mark, are asserted on the recorded ``{fragment_id:
    provider}`` map rather than on a return value, so a leak fails here.
    """
    from creek.config import LLMConfig, LLMRoutingConfig
    from creek.models import Authorship, PrivacyTier

    calls: dict[str, str] = {}

    class _RecordingClassifier:
        """Records which provider was handed which fragment; never calls out."""

        def __init__(self, config: LLMConfig) -> None:
            """Capture the resolved config — its ``provider`` is the assertion."""
            self.config = config
            self.asked = False

        @property
        def available(self) -> bool:
            """Always reachable; the availability gate is not under test."""
            return True

        def classify_with_reasoning(
            self,
            fragment: Fragment,
            content: str = "",
        ) -> LLMClassificationResult:
            """Record ``id -> provider`` and echo the fragment back unchanged."""
            _ = content
            assert fragment.id not in calls, f"classified {fragment.id} twice"
            calls[fragment.id] = self.config.provider
            self.asked = True
            return LLMClassificationResult(fragment=fragment, reasoning="")

    monkeypatch.setattr(
        "creek.classify.classify_engine.LLMClassifier",
        _RecordingClassifier,
    )

    vault = tmp_path / "vault"
    for frag_id, tier in (
        ("frag-route-marked", PrivacyTier.INTIMATE),
        ("frag-route-nomark", PrivacyTier.UNCLASSIFIED),
    ):
        _write_fragment(
            vault=vault,
            fragment=Fragment(
                id=frag_id,
                title="A note",
                source=FragmentSource(
                    platform=SourcePlatform.JOURNAL, author=Authorship.SELF
                ),
                privacy_tier=tier,
            ),
            body=_TIER_NEUTRAL_BODY,
        )
    assert _tier_map(vault)["frag-route-nomark"] == "unclassified"

    config = CreekConfig(
        llm=LLMRoutingConfig(
            default=LLMConfig(provider="ollama", model="qwen3:8b"),
            classification=LLMConfig(provider="anthropic", model="claude-haiku-4-5"),
        ),
    )

    run_classify(vault_path=vault, config=config, method="llm", force=False)

    assert calls == {
        "frag-route-marked": "ollama",  # the owner's mark keeps it local
        "frag-route-nomark": "anthropic",  # filed as personal, so the cloud may
    }


@pytest.mark.parametrize("force", [False, True])
def test_a_run_never_changes_a_recorded_tier(
    tmp_path: Path,
    force: bool,
) -> None:
    """A tier on record is the owner's, whatever the run learns (2026-12-23).

    Three journal entries at the three tiers, each given by the model the
    confessional, convinced voice that used to make a fragment ``intimate``.
    ``--force`` re-asks the model; it does not reopen the tier.
    """
    from creek.models import (
        Authorship,
        Confidence,
        PrivacyTier,
        VoiceClassification,
        VoiceRegister,
    )

    vault = tmp_path / "vault"
    recorded = {
        "frag-record-intim": PrivacyTier.INTIMATE,
        "frag-record-perso": PrivacyTier.PERSONAL,
        "frag-record-open1": PrivacyTier.OPEN,
    }
    for frag_id, tier in recorded.items():
        _write_fragment(
            vault=vault,
            fragment=Fragment(
                id=frag_id,
                title="Morning pages",
                source=FragmentSource(
                    platform=SourcePlatform.JOURNAL, author=Authorship.SELF
                ),
                privacy_tier=tier,
            ),
            body="ninety days of sobriety today",
        )
    confessional = VoiceClassification(
        voice_register=VoiceRegister.CONFESSIONAL,
        confidence=Confidence.CONVICTION,
    )

    def _confess(fragment: Fragment, content: str = "") -> LLMClassificationResult:
        """Return the verdict that used to raise a tier."""
        _ = content
        return LLMClassificationResult(
            fragment=fragment.model_copy(update={"voice": confessional}),
            reasoning="",
        )

    with patch(
        "creek.classify.classify_engine.LLMClassifier.classify_with_reasoning",
        side_effect=_confess,
    ):
        summary = run_classify(
            vault_path=vault, config=CreekConfig(), method="llm", force=force
        )

    assert _tier_map(vault) == {key: tier.value for key, tier in recorded.items()}
    assert summary.privacy_tiers_assigned == 0
    assert summary.classified == 3


def test_second_classify_run_assigns_no_tiers_and_changes_none(
    tmp_path: Path,
) -> None:
    """The tier pass is idempotent: run two reports zero assignments.

    ``classified_at`` is legitimately re-stamped on the non-preserved path,
    so a whole-file byte comparison would be meaningless here; the durable
    contract is that the id→tier mapping is identical and the new counter
    reports zero work on the second pass.
    """
    vault = tmp_path / "vault"
    _seed_tier_corpus(vault)

    first = run_classify(
        vault_path=vault,
        config=CreekConfig(),
        method="llm",
        force=False,
    )
    after_first = _tier_map(vault)

    second = run_classify(
        vault_path=vault,
        config=CreekConfig(),
        method="llm",
        force=False,
    )

    assert first.privacy_tiers_assigned == 5
    assert second.privacy_tiers_assigned == 0
    assert after_first == _EXPECTED_TIER_MAP
    assert _tier_map(vault) == _EXPECTED_TIER_MAP


def test_reatomized_children_carry_a_concrete_tier(tmp_path: Path) -> None:
    """FEAT-023 child fragments are persisted with a real tier, never unclassified.

    Re-atomization writes brand-new files through the ``VaultWriter``, a
    write path the root fragment never travels. If the children inherit the
    pre-tier root (or are minted fresh), the split silently re-introduces
    ``privacy_tier: unclassified`` rows into a vault the classify run just
    finished cleaning.
    """
    from creek.models import Authorship

    vault = tmp_path / "vault"
    root = Fragment(
        id="frag-reatom-root1",
        title="Morning pages",
        source=FragmentSource(
            platform=SourcePlatform.JOURNAL,
            author=Authorship.SELF,
        ),
    )
    _write_fragment(vault=vault, fragment=root, body=_MULTI_PARAGRAPH_BODY)

    config = CreekConfig()
    config.classification.reatomize = True

    with patch(
        "creek.classify.classify_engine.LLMClassifier.classify_with_reasoning",
        side_effect=lambda f, content="": LLMClassificationResult(
            fragment=f,
            reasoning="",
        ),
    ):
        run_classify(vault_path=vault, config=config, method="llm", force=False)

    # Every persisted fragment except the root came from the splitter. Keyed
    # by id (never by rglob position) so the assertion is order-independent.
    tiers = _tier_map(vault)
    children = {fid: tier for fid, tier in tiers.items() if fid != root.id}
    assert children, "FEAT-023 splitter wrote no child fragments to assert on"
    assert "unclassified" not in children.values()
    assert "<absent>" not in children.values()
    assert tiers[root.id] == "personal"


def test_tier_only_write_failure_lands_on_errors_without_aborting(
    tmp_path: Path,
) -> None:
    """An ``OSError`` from the tier-only writer is recorded, not fatal.

    Contract note for the implementation: this test patches
    ``creek.classify.classify_engine._write_tier_only`` — the narrow writer
    that stamps ONLY ``privacy_tier`` + ``voice_proxy_eligible`` onto a
    preserved fragment. A single unwritable file must not abort a 35k-file
    run, so the failure is appended to ``summary.errors`` and the remaining
    fragments still classify normally.
    """
    from creek.models import Authorship

    vault = tmp_path / "vault"
    _write_fragment(
        vault=vault,
        fragment=Fragment(
            id="frag-tierio-fail1",
            title="Morning pages",
            source=FragmentSource(
                platform=SourcePlatform.JOURNAL,
                author=Authorship.SELF,
            ),
        ),
        body=_TIER_NEUTRAL_BODY,
        method="llm",
    )
    _write_fragment(
        vault=vault,
        fragment=Fragment(
            id="frag-tierio-ok001",
            title="Scheduling",
            source=FragmentSource(
                platform=SourcePlatform.DISCORD,
                author=Authorship.SELF,
                channel="dm",
            ),
        ),
        body=_TIER_NEUTRAL_BODY,
    )

    with patch(
        "creek.classify.classify_engine._write_tier_only",
        side_effect=OSError("read-only file system"),
    ):
        summary = run_classify(
            vault_path=vault,
            config=CreekConfig(),
            method="llm",
            force=False,
        )

    assert len(summary.errors) == 1
    assert "read-only file system" in summary.errors[0]
    assert "frag-tierio-fail1" in summary.errors[0]
    # The run continued: the other fragment still got its real tier.
    assert _tier_map(vault)["frag-tierio-ok001"] == "personal"


# ---- Praxis-potential pass (issue #877) ------------------------------------
#
# Same discipline as the #876 tier block above: seed fragments with known
# ids, read the whole tree back off disk, and assert an explicit
# ``{fragment_id: praxis_potential}`` mapping. ``rglob`` does not sort, so
# never index into its output — a positional assertion can false-green
# against the live bug (before #877 every fragment in the 35k-fragment demo
# vault read ``praxis_potential: none``, so "the first file says none" was
# trivially true for the *wrong* reason).

_PRAXIS_SIGNAL_BODY = "notes from the week ahead\n- [ ] book the boiler service"
"""A body the deleted praxis regex table scored ``explicit`` (a task checkbox).

Deliberately free of frequency / phase / voice keywords so the rule
classifier's other axes cannot move and confuse the assertion, and free of
recovery keywords so the #876 tier heuristic stays driven by the platform.
"""


def _praxis_map(vault: Path) -> dict[str, str]:
    """Return ``{fragment_id: praxis_potential}`` read back off disk.

    Reads EVERY markdown file under ``01-Fragments`` (recursively) and keys
    the result by fragment id, so the assertion is independent of
    filesystem iteration order.
    """
    out: dict[str, str] = {}
    for path in (vault / "01-Fragments").rglob("*.md"):
        meta = frontmatter.load(str(path)).metadata
        if meta.get("type") != "fragment":
            continue
        out[str(meta["id"])] = str(meta.get("praxis_potential", "<absent>"))
    return out


_MODEL_EXPLICIT = "praxis:\n  potential: explicit\n"
"""The canned model's ``explicit`` praxis section."""


def _local_llm_config() -> CreekConfig:
    """A config whose every route is the local provider (no cloud consent)."""
    from creek.config import LLMConfig, LLMRoutingConfig

    return CreekConfig(
        llm=LLMRoutingConfig(
            default=LLMConfig(provider="ollama", model="qwen3:8b"),
            classification=LLMConfig(provider="ollama", model="qwen3:8b"),
        )
    )


def test_a_model_silent_on_praxis_writes_no_praxis_potential(
    tmp_path: Path,
) -> None:
    """A model answer with no ``praxis`` section changes no verdict (#2158).

    Until #2158 a keyword table here raised the checkbox fragment to
    ``explicit``. Praxis is a model judgment now, so a model that says nothing
    about it leaves every fragment's verdict as it found it: ``none`` stays
    ``none`` whatever the body says, and a recorded ``explicit`` is not
    demoted.
    """
    from creek.models import Authorship, PraxisPotential

    vault = tmp_path / "vault"
    _write_fragment(
        vault=vault,
        fragment=Fragment(
            id="frag-praxis-sig01",
            title="Week notes",
            source=FragmentSource(
                platform=SourcePlatform.MARKDOWN,
                author=Authorship.SELF,
            ),
        ),
        body=_PRAXIS_SIGNAL_BODY,
    )
    _write_fragment(
        vault=vault,
        fragment=Fragment(
            id="frag-praxis-none1",
            title="Week notes",
            source=FragmentSource(
                platform=SourcePlatform.MARKDOWN,
                author=Authorship.SELF,
            ),
        ),
        body=_TIER_NEUTRAL_BODY,
    )
    _write_fragment(
        vault=vault,
        fragment=Fragment(
            id="frag-praxis-keep1",
            title="Week notes",
            source=FragmentSource(
                platform=SourcePlatform.MARKDOWN,
                author=Authorship.SELF,
            ),
            praxis_potential=PraxisPotential.EXPLICIT,
        ),
        body=_TIER_NEUTRAL_BODY,
    )
    # Precondition: nothing is ``explicit`` by accident of the fixture
    # writer, and the signal-bearing fragment really does start at ``none``.
    assert _praxis_map(vault)["frag-praxis-sig01"] == "none"

    summary = run_classify(
        vault_path=vault,
        config=CreekConfig(),
        method="llm",
        force=False,
    )

    assert _praxis_map(vault) == {
        "frag-praxis-sig01": "none",  # a checkbox is not a verdict
        "frag-praxis-none1": "none",
        "frag-praxis-keep1": "explicit",  # never demoted
    }
    assert summary.praxis_marked == 0


def test_second_run_marks_no_praxis_and_changes_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A model agreeing with the recorded verdict marks nothing (#877, #2158).

    The second run is forced so the model really is asked again; it answers
    ``explicit`` both times, and only the first answer is a raise.
    """
    from creek.models import Authorship

    install_canned_provider(
        monkeypatch, CannedProvider({"Week notes": _MODEL_EXPLICIT})
    )
    vault = tmp_path / "vault"
    _write_fragment(
        vault=vault,
        fragment=Fragment(
            id="frag-praxis-idem1",
            title="Week notes",
            source=FragmentSource(
                platform=SourcePlatform.MARKDOWN,
                author=Authorship.SELF,
            ),
        ),
        body=_TIER_NEUTRAL_BODY,
    )

    first = run_classify(
        vault_path=vault, config=_local_llm_config(), method="llm", force=False
    )
    after_first = _praxis_map(vault)
    second = run_classify(
        vault_path=vault, config=_local_llm_config(), method="llm", force=True
    )

    assert first.praxis_marked == 1
    assert second.classified == 1
    assert second.praxis_marked == 0
    assert after_first == {"frag-praxis-idem1": "explicit"}
    assert _praxis_map(vault) == after_first


@pytest.mark.parametrize(
    ("force", "expected_praxis", "expected_marked"),
    [(False, "none", 0), (True, "explicit", 1)],
)
def test_preserved_fragment_gets_praxis_only_under_force(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    force: bool,
    expected_praxis: str,
    expected_marked: int,
) -> None:
    """A preserved ``llm``-stamped fragment gains praxis only with ``--force``.

    The verdict is the model's (#2158): without ``--force`` the model is not
    asked at all, so nothing can be raised.

    Deliberate asymmetry with the #876 tier pass. ``_write_tier_only`` is
    the narrow writer used on the OPS-001 resume short-circuit, and it is
    **not** widened to carry praxis: the tier exception exists because an
    untiered fragment is a live privacy hole, whereas a missing praxis
    verdict is a missing feature. Widening that writer would rewrite the
    praxis axis of every already-curated fragment in a mature vault
    without the operator asking.

    The tier still lands on the same run, which is what proves the
    short-circuit was genuinely taken rather than the fragment quietly
    reclassified.
    """
    from creek.models import Authorship

    install_canned_provider(
        monkeypatch, CannedProvider({"Morning pages": _MODEL_EXPLICIT})
    )
    vault = tmp_path / "vault"
    _write_fragment(
        vault=vault,
        fragment=Fragment(
            id="frag-praxis-prsv1",
            title="Morning pages",
            source=FragmentSource(
                platform=SourcePlatform.JOURNAL,
                author=Authorship.SELF,
            ),
        ),
        body=_TIER_NEUTRAL_BODY,
        method="llm",
    )

    summary = run_classify(
        vault_path=vault,
        config=_local_llm_config(),
        method="llm",
        force=force,
    )

    assert _praxis_map(vault) == {"frag-praxis-prsv1": expected_praxis}
    assert _tier_map(vault) == {"frag-praxis-prsv1": "personal"}
    assert summary.praxis_marked == expected_marked
    assert summary.preserved_llm == (0 if force else 1)


def test_praxis_pass_runs_after_the_router_reads_the_tier(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The #876 tier→router ordering holds, and a silent model marks no praxis.

    The #876 ordering is load-bearing security, not style: the per-tier
    router calls ``tier_of(fragment)`` to honour Intimate-never-cloud
    (#666 / ADR-0003), so the privacy tier has to be assigned in
    ``_prepare_fragment`` — before ``TierClassifiers.for_tier`` — and
    above the resume short-circuit. This test asserts both facts on one run:
    the recorded ``{fragment_id: provider}`` map is correct, and since
    #2158 a model that gave no praxis verdict leaves the checkbox fragment
    at ``none`` (the keyword pass that used to run after the router is
    gone).
    """
    from creek.config import LLMConfig, LLMRoutingConfig
    from creek.models import Authorship, PrivacyTier

    calls: dict[str, str] = {}

    class _RecordingClassifier:
        """Records which provider was handed which fragment; never calls out."""

        def __init__(self, config: LLMConfig) -> None:
            """Capture the resolved config — its ``provider`` is the assertion."""
            self.config = config
            self.asked = False

        @property
        def available(self) -> bool:
            """Always reachable; the availability gate is not under test."""
            return True

        def classify_with_reasoning(
            self,
            fragment: Fragment,
            content: str = "",
        ) -> LLMClassificationResult:
            """Record ``id -> provider`` and echo the fragment back unchanged."""
            _ = content
            assert fragment.id not in calls, f"classified {fragment.id} twice"
            calls[fragment.id] = self.config.provider
            self.asked = True
            return LLMClassificationResult(fragment=fragment, reasoning="")

    monkeypatch.setattr(
        "creek.classify.classify_engine.LLMClassifier",
        _RecordingClassifier,
    )

    vault = tmp_path / "vault"
    _write_fragment(
        vault=vault,
        fragment=Fragment(
            id="frag-order-journl",
            title="Morning pages",
            source=FragmentSource(
                platform=SourcePlatform.JOURNAL,
                author=Authorship.SELF,
            ),
            privacy_tier=PrivacyTier.INTIMATE,
        ),
        body=_PRAXIS_SIGNAL_BODY,
    )
    _write_fragment(
        vault=vault,
        fragment=Fragment(
            id="frag-order-essay1",
            title="On public transit",
            source=FragmentSource(
                platform=SourcePlatform.ESSAY,
                author=Authorship.SELF,
            ),
        ),
        body=_TIER_NEUTRAL_BODY,
    )
    assert set(_praxis_map(vault).values()) == {"none"}

    config = CreekConfig(
        llm=LLMRoutingConfig(
            default=LLMConfig(provider="ollama", model="qwen3:8b"),
            classification=LLMConfig(provider="anthropic", model="claude-haiku-4-5"),
        ),
    )

    run_classify(vault_path=vault, config=config, method="llm", force=False)

    assert calls == {
        "frag-order-journl": "ollama",  # Intimate → redirected to local
        "frag-order-essay1": "anthropic",  # non-Intimate → configured cloud
    }
    # The model echoed both fragments with no praxis verdict, so neither is
    # praxis, checkbox or not (#2158): there is no keyword pass after it.
    assert _praxis_map(vault) == {
        "frag-order-journl": "none",
        "frag-order-essay1": "none",
    }


# ---- Hashtag ``tags`` pass (issue #878) -------------------------------------
#
# Same discipline as the #876 tier and #877 praxis blocks above: seed
# fragments with known ids, read the whole tree back off disk, and assert an
# explicit ``{fragment_id: tags}`` mapping. ``rglob`` does not sort, so never
# index into its output — before #878 every fragment in the 35,330-fragment
# demo vault read ``tags: []``, so "the first file says []" was trivially true
# for the *wrong* reason.

_TAGS_SIGNAL_BODY = "notes from the week ahead\n\n#gardening"
"""A body carrying exactly one extractable hashtag.

``#gardening`` rather than ``#recovery`` on purpose: "recovery" is a
#876 privacy-heuristic keyword, and a body that moved the tier as well
as the tags would make a failure ambiguous. It is likewise free of
frequency / phase / voice keywords and of praxis markers so no other
axis moves.
"""


def _tags_map(vault: Path) -> dict[str, list[str]]:
    """Return ``{fragment_id: tags}`` read back off disk.

    Reads EVERY markdown file under ``01-Fragments`` (recursively) and
    keys the result by fragment id, so the assertion is independent of
    filesystem iteration order.
    """
    out: dict[str, list[str]] = {}
    for path in (vault / "01-Fragments").rglob("*.md"):
        meta = frontmatter.load(str(path)).metadata
        if meta.get("type") != "fragment":
            continue
        out[str(meta["id"])] = list(meta.get("tags", []))
    return out


def test_run_classify_extracts_tags(tmp_path: Path) -> None:
    """A classify run writes body hashtags to ``tags`` (#878).

    The classify pass is the *backfill* half of the fix — ingest is the
    other — and it matters because the operator's vault was ingested long
    before ``tags`` had any producer at all.

    Three fragments covering three distinct outcomes — extracted, nothing
    to extract, and already-recorded — so the mapping cannot pass by
    stamping everything alike, and the counter cannot pass by counting
    every visited file.
    """
    from creek.models import Authorship

    vault = tmp_path / "vault"
    _write_fragment(
        vault=vault,
        fragment=Fragment(
            id="frag-tags-signal1",
            title="Week notes",
            source=FragmentSource(
                platform=SourcePlatform.MARKDOWN,
                author=Authorship.SELF,
            ),
        ),
        body=_TAGS_SIGNAL_BODY,
    )
    _write_fragment(
        vault=vault,
        fragment=Fragment(
            id="frag-tags-plain01",
            title="Week notes",
            source=FragmentSource(
                platform=SourcePlatform.MARKDOWN,
                author=Authorship.SELF,
            ),
        ),
        body=_TIER_NEUTRAL_BODY,
    )
    _write_fragment(
        vault=vault,
        fragment=Fragment(
            id="frag-tags-alread1",
            title="Week notes",
            source=FragmentSource(
                platform=SourcePlatform.MARKDOWN,
                author=Authorship.SELF,
            ),
            tags=["gardening"],
        ),
        body=_TAGS_SIGNAL_BODY,
    )
    # Precondition: nothing is tagged by accident of the fixture writer.
    assert _tags_map(vault)["frag-tags-signal1"] == []

    summary = run_classify(
        vault_path=vault,
        config=CreekConfig(),
        method="llm",
        force=False,
    )

    assert _tags_map(vault) == {
        "frag-tags-signal1": ["gardening"],  # the hashtag was extracted
        "frag-tags-plain01": [],  # a plain note gains nothing
        "frag-tags-alread1": ["gardening"],  # already recorded, not duplicated
    }
    # Only the genuine addition is counted; re-deriving a tag the fragment
    # already carries is not work the operator needs reported.
    assert summary.tags_extracted == 1


def test_second_run_extracts_no_tags_and_changes_none(tmp_path: Path) -> None:
    """The tags pass is idempotent: run two reports zero extractions.

    ``classified_at`` is legitimately re-stamped on the non-preserved
    path, so a byte comparison would be meaningless; the durable contract
    is that the id→tags mapping is identical and the counter reports zero
    work the second time. A pass that re-appended (or reordered) would
    churn every fragment's frontmatter on every classify run forever.
    """
    from creek.models import Authorship

    vault = tmp_path / "vault"
    _write_fragment(
        vault=vault,
        fragment=Fragment(
            id="frag-tags-idem001",
            title="Week notes",
            source=FragmentSource(
                platform=SourcePlatform.MARKDOWN,
                author=Authorship.SELF,
            ),
        ),
        body=_TAGS_SIGNAL_BODY,
    )

    first = run_classify(
        vault_path=vault,
        config=CreekConfig(),
        method="llm",
        force=False,
    )
    after_first = _tags_map(vault)

    second = run_classify(
        vault_path=vault,
        config=CreekConfig(),
        method="llm",
        force=False,
    )

    assert first.tags_extracted == 1
    assert second.tags_extracted == 0
    assert after_first == {"frag-tags-idem001": ["gardening"]}
    assert _tags_map(vault) == after_first


# ---- Issue #1207: the free, non-destructive tags backfill -------------------
#
# #878 left the preserved short-circuit deliberately untagged, which made the
# operator's 35k-fragment vault — every file of it stamped
# ``classification_method: llm`` — reachable only through a paid
# ``creek classify --method llm --force``. The free alternative of the time,
# ``--method rules --force``, was destructive: it overwrote ``frequency`` /
# ``wavelength`` / ``voice`` with keyword output and re-stamped
# ``classification_method: rules`` (that method was deleted in #2157).
#
# #1207 closes that with a SIBLING narrow writer — ``_write_tags_only`` beside
# ``_write_tier_only`` — rather than by widening the tier writer. A writer
# whose scope is its name is auditable; one whose scope is a parameter is not,
# and these run over already-classified user vaults. ``_write_tier_only``'s
# #876 promise ("changes ONLY the privacy-tier fields") is therefore unchanged.
#
# The hard constraint is non-destructiveness, and it is what the tests below
# actually assert: tags land, every other frontmatter field is byte-identical,
# no classification re-runs, and no LLM is called.


@pytest.mark.parametrize("force", [False, True])
def test_preserved_fragment_gains_tags_without_force(
    tmp_path: Path,
    force: bool,
) -> None:
    """A preserved ``llm``-stamped fragment gains tags with or without ``--force``.

    This **reverses** #878's residual (and the test that pinned it). The
    reasoning that justified the asymmetry for praxis does not survive
    contact with the tags axis: hashtag extraction is a lossless
    mechanical restatement of literal author-written syntax, not a
    judgment, and ``tags_pass.merge`` is a union that cannot drop a tag
    an operator hand-wrote. So the free pass can run on the short-circuit
    without threatening either of the two things OPS-001 protects —
    operator curation and paid tokens.

    The tier still lands on the same run, which is what proves the
    short-circuit was genuinely taken rather than the fragment quietly
    reclassified.
    """
    from creek.models import Authorship

    vault = tmp_path / "vault"
    _write_fragment(
        vault=vault,
        fragment=Fragment(
            id="frag-tags-presrv1",
            title="Week notes",
            source=FragmentSource(
                platform=SourcePlatform.MARKDOWN,
                author=Authorship.SELF,
            ),
        ),
        body=_TAGS_SIGNAL_BODY,
        method="llm",
    )

    summary = run_classify(
        vault_path=vault,
        config=CreekConfig(),
        method="llm",
        force=force,
    )

    assert _tags_map(vault) == {"frag-tags-presrv1": ["gardening"]}
    assert summary.tags_extracted == 1
    assert summary.preserved_llm == (0 if force else 1)


def _seed_preserved_tagged_fragment(
    vault: Path,
    frag_id: str,
    *,
    tags: list[str] | None = None,
    tier: str | None = "open",
) -> Path:
    """Write one ``llm``-stamped fragment carrying :data:`_TAGS_SIGNAL_BODY`.

    Args:
        vault: Vault root.
        frag_id: Fragment id (also the file stem).
        tags: Tags already recorded on the fragment; ``None`` for none.
        tier: ``privacy_tier`` to stamp. Pass ``"open"`` so the #876 pass
            has nothing to do and the tags write is the *only* mutation
            the run can make; pass ``None`` to leave the fragment
            untiered and exercise both writers on one file.

    Returns:
        Path to the freshly-written file.
    """
    from creek.models import Authorship, PrivacyTier

    fragment = Fragment(
        id=frag_id,
        title="Week notes",
        source=FragmentSource(
            platform=SourcePlatform.MARKDOWN,
            author=Authorship.SELF,
        ),
        tags=tags or [],
    )
    if tier is not None:
        fragment = fragment.model_copy(update={"privacy_tier": PrivacyTier(tier)})
    return _write_fragment(
        vault=vault,
        fragment=fragment,
        body=_TAGS_SIGNAL_BODY,
        method="llm",
    )


def test_preserved_tags_backfill_touches_no_other_frontmatter_field(
    tmp_path: Path,
) -> None:
    """The backfill rewrites ``tags`` and leaves every other byte alone.

    This is the point of the whole issue, not a nicety: the writer runs
    over already-classified user vaults, so "adds tags" is worth nothing
    unless "and changes nothing else" is provable. The expectation is
    built by re-serialising the file's own frontmatter with **only**
    ``tags`` substituted, so any extra key, any dropped key, any
    re-ordering, any re-stamped ``classification_method`` /
    ``classified_at``, and any change to the markdown body all fail the
    comparison.

    The fragment is seeded with a real ``privacy_tier`` so the #876 pass
    owns nothing here and the tags write is the only mutation available.
    """
    vault = tmp_path / "vault"
    path = _seed_preserved_tagged_fragment(vault, "frag-tags-narrow1")
    before = frontmatter.load(str(path))
    expected = frontmatter.dumps(
        frontmatter.Post(
            content=before.content,
            **{**before.metadata, "tags": ["gardening"]},
        ),
    )

    summary = run_classify(
        vault_path=vault,
        config=CreekConfig(),
        method="llm",
        force=False,
    )

    assert summary.preserved_llm == 1
    assert summary.classified == 0
    assert path.read_text(encoding="utf-8") == expected


def test_preserved_tags_backfill_is_idempotent_to_the_byte(
    tmp_path: Path,
) -> None:
    """A second backfill over an unchanged vault rewrites nothing.

    Unlike the non-preserved path — where ``classified_at`` is
    legitimately re-stamped every run, so only the id→tags mapping can be
    compared — the preserved path must not touch the file at all once the
    tags are recorded. A byte comparison is therefore both available and
    the strongest available statement of idempotence.
    """
    vault = tmp_path / "vault"
    path = _seed_preserved_tagged_fragment(vault, "frag-tags-idemp01")

    first = run_classify(
        vault_path=vault,
        config=CreekConfig(),
        method="llm",
        force=False,
    )
    after_first = path.read_text(encoding="utf-8")

    second = run_classify(
        vault_path=vault,
        config=CreekConfig(),
        method="llm",
        force=False,
    )

    assert first.tags_extracted == 1
    assert second.tags_extracted == 0
    assert path.read_text(encoding="utf-8") == after_first


def test_preserved_tags_backfill_keeps_the_tier_written_on_the_same_run(
    tmp_path: Path,
) -> None:
    """Both narrow writers can fire on one file without clobbering each other.

    An untiered, ``llm``-stamped fragment carrying a hashtag is the one
    input that makes the #876 tier writer and the #1207 tags writer both
    run over the same file in the same pass. Each composes on the
    frontmatter the previous one left behind, so a tags write built from
    the frontmatter as originally *read* would silently revert the tier —
    re-opening the cloud-egress hole #876 exists to close. Both fields
    are asserted on one run.
    """
    vault = tmp_path / "vault"
    _seed_preserved_tagged_fragment(vault, "frag-tags-both001", tier=None)

    summary = run_classify(
        vault_path=vault,
        config=CreekConfig(),
        method="llm",
        force=False,
    )

    assert _tags_map(vault) == {"frag-tags-both001": ["gardening"]}
    assert _tier_map(vault) == {"frag-tags-both001": "personal"}
    assert summary.privacy_tiers_assigned == 1
    assert summary.tags_extracted == 1


def test_preserved_tags_backfill_never_drops_a_recorded_tag(
    tmp_path: Path,
) -> None:
    """Hand-written tags survive the backfill, re-spelled but never lost.

    ``tags`` is a field operators edit in Obsidian, and the backfill now
    runs unasked over every preserved fragment in a mature vault, so the
    union contract has to hold at the engine boundary and not only in
    ``tags_pass``. Recorded-first ordering is asserted too: a merge that
    appended the extractor's output ahead of the operator's would churn
    the frontmatter of every curated fragment.
    """
    vault = tmp_path / "vault"
    _seed_preserved_tagged_fragment(
        vault,
        "frag-tags-keep001",
        tags=["Week_Notes"],
    )

    run_classify(
        vault_path=vault,
        config=CreekConfig(),
        method="llm",
        force=False,
    )

    assert _tags_map(vault) == {"frag-tags-keep001": ["week-notes", "gardening"]}


def test_preserved_tags_backfill_makes_no_llm_call(tmp_path: Path) -> None:
    """The backfill is free: an ``llm``-stamped vault costs zero calls.

    The acceptance criterion of #1207, asserted at the only boundary that
    can prove it — the provider call itself. Before this change the same
    vault could only gain tags through ``creek classify --method llm
    --force``, which re-sends every fragment to the configured provider.
    """
    vault = tmp_path / "vault"
    _seed_preserved_tagged_fragment(vault, "frag-tags-free001")

    with patch.object(
        LLMClassifier,
        "classify_with_reasoning",
        autospec=True,
    ) as classify_call:
        summary = run_classify(
            vault_path=vault,
            config=CreekConfig(),
            method="llm",
            force=False,
        )

    assert classify_call.call_count == 0
    assert summary.tags_extracted == 1
    assert _tags_map(vault) == {"frag-tags-free001": ["gardening"]}


def test_tags_only_write_failure_lands_on_errors_without_aborting(
    tmp_path: Path,
) -> None:
    """An ``OSError`` from the tags-only writer is recorded, not fatal.

    Contract note for the implementation: this test patches
    ``creek.classify.classify_engine._write_tags_only`` — the sibling of
    ``_write_tier_only``, narrow by *name* rather than by parameter. The
    same contract the tier writer honours applies: one unwritable file
    must not abort a 35k-file run, so the failure is appended to
    ``summary.errors`` naming the fragment, and the rest of the vault
    still backfills.
    """
    from creek.models import Authorship

    vault = tmp_path / "vault"
    _seed_preserved_tagged_fragment(vault, "frag-tags-ioerr01")
    _write_fragment(
        vault=vault,
        fragment=Fragment(
            id="frag-tags-ioerr02",
            title="Week notes",
            source=FragmentSource(
                platform=SourcePlatform.MARKDOWN,
                author=Authorship.SELF,
            ),
        ),
        body=_TAGS_SIGNAL_BODY,
    )

    with patch(
        "creek.classify.classify_engine._write_tags_only",
        side_effect=OSError("read-only file system"),
    ):
        summary = run_classify(
            vault_path=vault,
            config=CreekConfig(),
            method="llm",
            force=False,
        )

    assert len(summary.errors) == 1
    assert "read-only file system" in summary.errors[0]
    assert "frag-tags-ioerr01" in summary.errors[0]
    # The run continued: the non-preserved fragment still got its tags
    # through the ordinary write path, which this patch does not touch.
    assert _tags_map(vault)["frag-tags-ioerr02"] == ["gardening"]
