"""``creek.report`` MCP tool — produce a vault-state report (FEAT-011).

Wraps the CLI's report dispatcher. The accepted types come from
:data:`creek.surface_modes.REPORT_TYPES`, the same declaration ``creek report``
reads, so a type added to one surface reaches the other without anybody
remembering to copy it across. Until #1253 this module carried its own retyped
tuple listing six of the eleven types; ``unnamed``, ``fingerprint``,
``paradox``, ``synchronicity`` and ``wavelength`` were not refused, they were
*absent* — an MCP caller was told they were not report types at all.

Being reachable is not the same as being served unconditionally. Two gates sit
above the generators, and both answer **by name**:

- **Tier-blind types** (:data:`_TIER_BLIND_GENERATORS`). Four generators take no
  :class:`~creek.classify.privacy_filter.PrivacyTierOverride` at all, so there
  is no way to honour ``privacy_tier_ceiling`` while running them — serving
  ``paradox`` at ``ceiling=open`` would distil ``intimate`` fragments into
  ``10-Liminal/Paradoxes/``, which is precisely the leak #968 closed for the
  other six. They are therefore served **only at ``ceiling=all``**, the ceiling
  ``creek report`` itself runs them under, and refused below it with the reason
  stated. Widening them is a change to those four generators, not to this file.
- **``wavelength``** needs a period, exactly as ``creek report --type
  wavelength --period`` does, so the tool takes one; an unparseable or missing
  period is refused rather than guessed at.

Tier ceiling (#968, closed). ``privacy_tier_ceiling`` is converted here by
:func:`creek_mcp.tier_ceiling.to_privacy_override` and threaded into every
ceiling-aware generator, each of which admits a note only when
:func:`creek.classify.privacy_filter.within_ceiling` says its *raw*
frontmatter clears :func:`~creek.classify.privacy_filter.tier_within_override`'s
hard rank cutoff. A missing ``privacy_tier`` key fails closed to
``intimate``: the model would default it to ``unclassified``, which ranks
with ``personal`` and would be *admitted* at ``ceiling=personal``.

What #968 closed was **write-side, not read-side**, and that framing is why
the gap survived two earlier sweeps. This tool returns only
``report_paths`` — never a tag, a title, or a body — so its response envelope
was canary-free at ``ceiling=open`` for the whole life of the bug and no
response-level test could ever have caught it. The evidence lives only in the
bytes of the artifacts a call writes; the reproduction was an ``intimate``
fragment's tag appearing verbatim in ``00-Creek-Meta/Tag-Garden.md`` *and* in
the append-only ``00-Creek-Meta/Processing-Log/tag-history.json``. That is
also why ``tag-history.json`` entries now record the ``tier_ceiling`` they
were taken under: counts from two different ceilings survey two different
corpora and are not comparable.

One consequence must be printed on the tin: ``TagGardenGenerator`` scans five
directories, and the four beyond ``01-Fragments`` (``02-Threads``,
``03-Eddies``, ``04-Praxis``, ``08-Decisions``) hold note types with no
``privacy_tier`` field at all, so the fail-closed read ranks them
``intimate``. **A ceiling-filtered tag garden is fragment-derived only.**
Those notes are derived from fragments and untierable by construction — a
Decision note's ``title:`` is a source fragment's title verbatim — so reading
them at ``ceiling=open`` would hand back what a ``ceiling=all`` run distilled
there.

Neither canonical read-gate primitive fits, and both were considered:
``refuse_above_ceiling`` *refuses*, which would make the reports unreachable
rather than tier-correct, and ``iter_admitted_fragments`` summarises
``personal`` bodies rather than dropping them (a summary stub written into
``### Sample Passages`` is a leak with extra steps) while reading the tier
through the validated model, which fails open on a missing key.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, timedelta
from typing import TYPE_CHECKING, Any, Final

from creek.config import CONFIG_LOAD_FAILURES, CreekConfig, load_vault_config
from creek.generate.ai_style.fingerprint import build_fingerprint, save_fingerprint
from creek.generate.decisions import generate_decisions
from creek.generate.lexicon import generate_lexicon
from creek.generate.liminal_judge import (
    LiminalJudge,
    LiminalJudgmentRefusedError,
    liminal_judge_from_config,
)
from creek.generate.paradox import (
    PARADOX_EMBEDDINGS_UNAVAILABLE_REASON,
    ParadoxEmbeddingsUnavailableError,
    generate_paradoxes,
)
from creek.generate.synchronicity import generate_synchronicities
from creek.generate.tags import TagGardenGenerator
from creek.generate.unnamed import UnnamedDigestGenerator
from creek.generate.voice import VoiceProfileGenerator
from creek.generate.voice_judge import VoiceJudgmentRefusedError
from creek.generate.wavelength import (
    PERIOD_HELP,
    ModeProfileGenerator,
    generate_phase_map,
    resolve_period,
)
from creek.link.embeddings import (
    EMBEDDING_MODEL_UNAVAILABLE_REASON,
    EmbeddingLinker,
    EmbeddingModelUnavailableError,
)
from creek.surface_modes import REPORT_TYPES
from creek_mcp.audit import MCPAuditLog
from creek_mcp.config_refusal import config_unavailable_refusal
from creek_mcp.tier_ceiling import TierCeiling, refusal_response, to_privacy_override
from creek_mcp.tools.link import admitted_by_pin
from creek_mcp.tools.voice_profiles import voice_judge_for

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from creek.classify.privacy_filter import PrivacyTierOverride

TOOL_NAME = "creek.report"

logger = logging.getLogger(__name__)

_CONFIG_UNAVAILABLE_PREFIX: Final[str] = "report unavailable: "
"""How a refusal for an unloadable vault config opens; a type name follows (#2096)."""


class _ConfigUnavailableError(Exception):
    """The served vault's config failed to load inside a report generator.

    Raised only by :func:`_vault_config`, so :func:`report_tool`'s catch for it
    covers the config read alone and never a generator's own ``OSError`` or
    ``ValueError``, which still escape as the bugs they are.

    Attributes:
        cause: What :func:`~creek.config.load_vault_config` raised.
    """

    def __init__(self, cause: Exception) -> None:
        """Carry *cause*, whose type name is all the refusal may say.

        Args:
            cause: The config-load failure.
        """
        super().__init__(type(cause).__name__)
        self.cause = cause


@dataclass(frozen=True)
class _ReportRequest:
    """Everything a report generator may need, in one shape.

    A uniform argument keeps :data:`_MCP_REPORTS` a plain ``{name: callable}``
    dict even though ``wavelength`` needs a period and the other ten do not.
    The alternative — a second dispatch path for the one type with an extra
    parameter — is the shape that let ``wavelength`` fall out of the surface
    inventory in the first place (#1027, #1253).

    Attributes:
        vault_path: Vault root.
        override: The caller's ceiling, already converted.
        period: The raw ``period`` argument; meaningful only to ``wavelength``.
    """

    vault_path: Path
    override: PrivacyTierOverride
    period: str | None


def _vault_config(request: _ReportRequest) -> CreekConfig:
    """Load *request*'s vault config — or ``CREEK_CONFIG``, if that is set.

    The name is a slight overstatement and the precedence is worth knowing:
    :func:`~creek.config.load_vault_config` consults ``CREEK_CONFIG`` *before*
    the vault's own file, so a server process that inherited that variable will
    rank one vault's exemplars under another vault's weighting. That is the
    established repo-wide behaviour — every caller of the shared resolver
    behaves identically — and #1313 deliberately did not change it.

    This wrapper survives the convergence in #1409 rather than being inlined,
    because it adapts the shared resolver to the :class:`_ReportRequest` shape
    the generator table is keyed on, and because the laziness below is a
    contract of this module rather than of the resolver.

    Resolution is lazy, per generator, rather than eager in ``report_tool``.
    That construction serves all eleven report types, eight of which read no
    config at all today; resolving there would turn a stale-but-harmless vault
    config into an unhandled ``ValidationError`` (``CreekConfig`` forbids
    extras) and a dangling ``CREEK_CONFIG`` into a ``FileNotFoundError`` on
    ``report_type="tags"``.

    ``warn_on_missing=False`` keeps the MCP surface quiet: a config-less vault
    is an ordinary case here, and the tool's contract is a structured
    response, not log noise.

    Args:
        request: The resolved report request.

    Returns:
        The vault's fully-validated :class:`~creek.config.CreekConfig`.

    Raises:
        _ConfigUnavailableError: When the config cannot load (#2096), so
            :func:`report_tool` refuses by type name without catching any
            generator's own failures.
    """
    try:
        return load_vault_config(request.vault_path)
    except CONFIG_LOAD_FAILURES as exc:
        raise _ConfigUnavailableError(exc) from exc


def _liminal_judge(request: _ReportRequest) -> LiminalJudge:
    """Return the model that judges decisions and paradoxes on this surface.

    The vault's own ``classification`` routes under the model pin (#2160).

    Args:
        request: The resolved report request.

    Returns:
        The judge; its routes, possibly none, are resolved on first use.
    """
    return liminal_judge_from_config(_vault_config(request), admit=admitted_by_pin)


def _generate_tags(request: _ReportRequest) -> list[Path]:
    """Render the Tag Garden.

    Args:
        request: The resolved report request.

    Returns:
        The written garden path.
    """
    return [
        TagGardenGenerator(
            vault_path=request.vault_path,
            override=request.override,
        ).generate_garden(),
    ]


def _refuse_unjudged(unjudged: dict[str, VoiceJudgmentRefusedError]) -> None:
    """Raise the refusal of a register left unjudged, if any (#2161).

    Args:
        unjudged: Register to refusal, as the generator reported them.

    Raises:
        VoiceJudgmentRefusedError: The unavailable refusal before a failed
            call's, since no retry fixes the first.
    """
    refusals = sorted(unjudged.values(), key=lambda refusal: not refusal.unavailable)
    if refusals:
        raise refusals[0]


def _generate_voice(request: _ReportRequest) -> list[Path]:
    """Render the per-register voice profiles.

    Every profile is written with its measurements; a register no model
    judged then refuses the call (#2161).

    Args:
        request: The resolved report request.

    Returns:
        One path per rendered profile.
    """
    config = _vault_config(request)
    unjudged: dict[str, VoiceJudgmentRefusedError] = {}
    written = VoiceProfileGenerator(
        override=request.override,
        audience_weighting=config.voice_audience_weighting,
        judge=voice_judge_for(config, None),
        on_unjudged=unjudged.__setitem__,
    ).generate_all_profiles(request.vault_path)
    _refuse_unjudged(unjudged)
    return written


def _generate_lexicon(request: _ReportRequest) -> list[Path]:
    """Render the voice glossary and metaphor index (#580).

    Args:
        request: The resolved report request.

    Returns:
        One path per rendered lexicon page.
    """
    _lexicon, written_paths = generate_lexicon(
        request.vault_path,
        override=request.override,
        judge=voice_judge_for(_vault_config(request), None),
    )
    return written_paths


def _generate_decisions(request: _ReportRequest) -> list[Path]:
    """Draft Decision notes from decision-signalling fragments (#581).

    ``DecisionsReport.withheld`` — the count ``creek report --type decisions``
    prints on stdout since #1487 — is deliberately dropped here rather than
    surfaced in the MCP envelope. ``_admitted_decision_fragments`` evaluates
    the tier ceiling *before* the intimate screen, so a fragment the ceiling
    already refused is never counted: the field is structurally zero at every
    ceiling below ``intimate``. It can be nonzero at ``ceiling=intimate`` as
    well as ``ceiling=all`` — ``tier_within_override`` admits a tier when its
    rank is ``<=`` the ceiling's, and ``intimate`` ranks equal to itself, so
    an intimate (or fail-closed keyless) fragment clears the ceiling and then
    meets the unconditional screen. Two of the four ceilings, not one.
    Carrying it would mean
    widening :data:`_MCP_REPORTS`' uniform
    ``Callable[[_ReportRequest], list[Path]]`` across all eleven report types,
    ten of which could never populate it, for one reachable cell — the wrong
    trade to make inside a bug fix. The envelope gap is tracked in #1511.

    Args:
        request: The resolved report request.

    Returns:
        One path per written Decision note.
    """
    return list(
        generate_decisions(
            request.vault_path,
            override=request.override,
            judge=_liminal_judge(request),
        ).notes,
    )


def _generate_rhetorical_patterns(request: _ReportRequest) -> list[Path]:
    """Render the per-register rhetorical-move notes (#582).

    The moves are the model's (#2161); a register no model judged gets no
    note and refuses the call.

    Args:
        request: The resolved report request.

    Returns:
        One path per rendered note.
    """
    config = _vault_config(request)
    unjudged: dict[str, VoiceJudgmentRefusedError] = {}
    written = VoiceProfileGenerator(
        override=request.override,
        audience_weighting=config.voice_audience_weighting,
        judge=voice_judge_for(config, None),
        on_unjudged=unjudged.__setitem__,
    ).generate_rhetorical_patterns(request.vault_path)
    _refuse_unjudged(unjudged)
    return written


def _generate_mode_profiles(request: _ReportRequest) -> list[Path]:
    """Render the per-mode engagement profiles (#583).

    Args:
        request: The resolved report request.

    Returns:
        One path per rendered profile.
    """
    return ModeProfileGenerator().generate_mode_profiles(
        request.vault_path,
        override=request.override,
    )


def _generate_wavelength(request: _ReportRequest) -> list[Path]:
    """Write the descriptive wavelength phase-map for the requested period.

    Shares :func:`creek.generate.wavelength.generate_phase_map` with ``creek
    report --type wavelength`` so the two surfaces cannot disagree about the
    corpus, the emptiness check, or the weekly/monthly choice.

    Args:
        request: The resolved report request.

    Returns:
        The written phase-map path, or an empty list when no admitted fragment
        carries a classified wavelength phase — a genuine "nothing to report",
        not a failure. Also empty when the period does not parse, which
        :func:`report_tool` refuses before reaching here; the branch is
        defensive so a future caller cannot get a silent misdated map.
    """
    resolved = resolve_period(request.period)
    if resolved is None:
        return []
    mode, anchor = resolved
    written = generate_phase_map(
        request.vault_path,
        mode=mode,
        anchor=anchor,
        override=request.override,
    )
    return [] if written is None else [written]


def _generate_unnamed(request: _ReportRequest) -> list[Path]:
    """Write this week's Unnamed digest.

    Args:
        request: The resolved report request.

    Returns:
        The written digest path.
    """
    config = _vault_config(request)
    generator = UnnamedDigestGenerator(
        embedding_linker=EmbeddingLinker(config=config.embeddings),
    )
    today = date.today()
    week_start = today - timedelta(days=today.weekday())
    return [generator.generate_weekly_digest(request.vault_path, week_start)]


def _generate_fingerprint(request: _ReportRequest) -> list[Path]:
    """Build and persist the voice fingerprint (FEAT-040.2).

    Args:
        request: The resolved report request.

    Returns:
        The written fingerprint path, or an empty list when the vault holds no
        self-authored fragment to build one from.
    """
    config = _vault_config(request)
    fingerprint = build_fingerprint(
        request.vault_path,
        config.ai_style,
        audience_weighting=config.voice_audience_weighting,
    )
    if fingerprint.fragment_count == 0:
        return []
    return [save_fingerprint(fingerprint, request.vault_path, config.ai_style)]


def _generate_paradox(request: _ReportRequest) -> list[Path]:
    """Write Paradox notes for contradictory fragment pairs (#711).

    Args:
        request: The resolved report request.

    Returns:
        One path per written note; empty when no contradictory pair is found.
    """
    config = _vault_config(request)
    return generate_paradoxes(
        request.vault_path,
        config.embeddings,
        judge=liminal_judge_from_config(config, admit=admitted_by_pin),
        cross_level=config.lint.paradox_cross_level,
    )


def _generate_synchronicity(request: _ReportRequest) -> list[Path]:
    """Write Synchronicity notes for pairs a model calls coincidences (#2238).

    The model is the vault's ``classification`` route under the model pin,
    as for the paradox report; a refusal surfaces as the tool's refusal.

    Args:
        request: The resolved report request.

    Returns:
        One path per written note; empty when no pair qualifies.
    """
    config = _vault_config(request)
    return generate_synchronicities(
        request.vault_path,
        config.embeddings,
        judge=liminal_judge_from_config(config, admit=admitted_by_pin),
    )


_MCP_REPORTS: Final[dict[str, Callable[[_ReportRequest], list[Path]]]] = {
    "tags": _generate_tags,
    "unnamed": _generate_unnamed,
    "voice": _generate_voice,
    "fingerprint": _generate_fingerprint,
    "decisions": _generate_decisions,
    "lexicon": _generate_lexicon,
    "rhetorical-patterns": _generate_rhetorical_patterns,
    "mode-profiles": _generate_mode_profiles,
    "paradox": _generate_paradox,
    "synchronicity": _generate_synchronicity,
    "wavelength": _generate_wavelength,
}
"""One entry per :data:`creek.surface_modes.REPORT_TYPES` name.

``tests/test_mcp_write_tools.py`` asserts the two sets are equal, which is what
turns a CLI report type added without an MCP branch into a failing build rather
than a type an agent is told does not exist.
"""

_TIER_BLIND_GENERATORS: Final[dict[str, str]] = {
    "unnamed": "creek.generate.unnamed.UnnamedDigestGenerator",
    "fingerprint": "creek.generate.ai_style.fingerprint.build_fingerprint",
    "paradox": "creek.generate.paradox.generate_paradoxes",
    "synchronicity": "creek.generate.synchronicity.generate_synchronicities",
}
"""Report types whose generator accepts no ``PrivacyTierOverride``.

The value is the symbol a reader should go and widen. Serving these below
``ceiling=all`` would write above-ceiling content into vault artifacts with no
way to filter it, so they are refused there — by name, and saying why.
"""


def _tier_blind_refusal(report_type: str, ceiling: TierCeiling) -> str | None:
    """Return why *report_type* cannot be served at *ceiling*, if it cannot.

    Args:
        report_type: A name from :data:`creek.surface_modes.REPORT_TYPES`.
        ceiling: The caller's declared ceiling.

    Returns:
        A refusal reason naming the un-filterable generator, or ``None`` when
        the type is filterable or the caller already asked for no filtering.
    """
    generator = _TIER_BLIND_GENERATORS.get(report_type)
    if generator is None or ceiling is TierCeiling.ALL:
        return None
    return (
        f"report_type {report_type!r} has no tier-filtered generator "
        f"({generator} accepts no PrivacyTierOverride), so it is served only at "
        f"privacy_tier_ceiling='all' — the ceiling `creek report` itself runs it "
        f"under. Requested {ceiling.value!r}."
    )


def report_tool(
    *,
    vault_path: Path,
    report_type: str = "tags",
    period: str | None = None,
    privacy_tier_ceiling: TierCeiling = TierCeiling.OPEN,
    consumer: str = "unknown",
) -> dict[str, Any]:
    """Generate the requested report and return its written path(s).

    Reports iterate vault content internally rather than operating on a
    caller-supplied fragment list, so ``affected_fragment_ids`` is the
    empty list and ``created_path`` carries the rendered file location.
    The three refusals — unknown type, tier-blind type, unparseable period —
    all come before the ceiling is converted and before the vault is touched,
    so a refused call writes nothing at all, not even an audit entry.

    A fourth comes after the vault is read and before anything is written:
    ``unnamed`` embeds the week's fragments before it writes its digest or
    history record, so a local model that cannot load answers the fixed
    :data:`~creek.link.embeddings.EMBEDDING_MODEL_UNAVAILABLE_REASON` rather
    than letting the exception's message — model name, cache directory, the
    loader's own error — reach the client through FastMCP (#2065). It, too,
    writes no audit entry. ``paradox`` and ``synchronicity`` read only the
    parquet cache and never load the model, so they cannot reach it.

    A fifth sits in the same place: the eight types that read the vault config
    (``voice``, ``lexicon``, ``rhetorical-patterns``, ``decisions``,
    ``unnamed``, ``fingerprint``, ``paradox``, ``synchronicity``) refuse a
    config that cannot load as ``report unavailable: <TypeName>`` (#2096),
    again before any write and with no audit entry. The other three read no
    config and are unaffected. ``lexicon`` joined them in #2161 and
    ``decisions`` in #2160: their model routes are the vault's.

    A seventh is the decisions and paradox judgment (#2160): both are judged by
    a model (the same routes), ``decisions`` now reads the vault config, and a
    run with candidates and no model refuses with the judge's fixed reason;
    ``paradox`` with no cached embeddings refuses with
    :data:`~creek.generate.paradox.PARADOX_EMBEDDINGS_UNAVAILABLE_REASON`.
    Neither writes anything first.

    A sixth is the voice judgment (#2161): ``voice``, ``lexicon`` and
    ``rhetorical-patterns`` are judged by a model (the vault's
    ``classification`` routes under the model pin), and a register no model
    judged refuses the call with the judge's fixed reason. ``voice`` writes
    every profile's measurements first; the other two write nothing.

    Args:
        vault_path: Vault root.
        report_type: One of :data:`creek.surface_modes.REPORT_TYPES`.
        period: Required by ``wavelength`` and ignored by every other type —
            ``"weekly"``, ``"monthly"``, an ISO week (``YYYY-Www``) or a month
            (``YYYY-MM``).
        privacy_tier_ceiling: The caller's ceiling (#968).
        consumer: Audit-trail attribution.

    Returns:
        The ``"ok"`` envelope with ``report_paths``, or a structured refusal.
    """
    if report_type not in REPORT_TYPES:
        return refusal_response(
            tool=TOOL_NAME,
            ceiling=privacy_tier_ceiling,
            reason=(
                f"unsupported report_type {report_type!r}; "
                f"valid types: {', '.join(REPORT_TYPES)}"
            ),
        )
    blind = _tier_blind_refusal(report_type, privacy_tier_ceiling)
    if blind is not None:
        return refusal_response(
            tool=TOOL_NAME,
            ceiling=privacy_tier_ceiling,
            reason=blind,
        )
    if report_type == "wavelength" and resolve_period(period) is None:
        return refusal_response(
            tool=TOOL_NAME,
            ceiling=privacy_tier_ceiling,
            reason=(
                f"report_type 'wavelength' needs a period — {PERIOD_HELP}; "
                f"got {period!r}"
            ),
        )
    try:
        written_paths = _MCP_REPORTS[report_type](
            _ReportRequest(
                vault_path=vault_path,
                override=to_privacy_override(privacy_tier_ceiling),
                period=period,
            ),
        )
    except EmbeddingModelUnavailableError as exc:
        # Type name in the message, the engine's detail on the traceback only.
        logger.exception(
            "report %s refused as unavailable: %s", report_type, type(exc).__name__
        )
        return refusal_response(
            tool=TOOL_NAME,
            ceiling=privacy_tier_ceiling,
            reason=EMBEDDING_MODEL_UNAVAILABLE_REASON,
        )
    except (VoiceJudgmentRefusedError, LiminalJudgmentRefusedError) as exc:
        # Fixed text only (#2161). ``voice`` wrote its measurements first and
        # is not audited, like every other refusal of this tool.
        return refusal_response(
            tool=TOOL_NAME,
            ceiling=privacy_tier_ceiling,
            reason=exc.reason,
        )
    except ParadoxEmbeddingsUnavailableError:
        return refusal_response(
            tool=TOOL_NAME,
            ceiling=privacy_tier_ceiling,
            reason=PARADOX_EMBEDDINGS_UNAVAILABLE_REASON,
        )
    except _ConfigUnavailableError as exc:
        # Every config-reading generator reads before it writes, so a refusal
        # here leaves no file and, like the others, no audit entry (#2096).
        return config_unavailable_refusal(
            tool=TOOL_NAME,
            ceiling=privacy_tier_ceiling,
            prefix=_CONFIG_UNAVAILABLE_PREFIX,
            exc=exc.cause,
        )
    relative_paths = [str(p.relative_to(vault_path)) for p in written_paths]
    MCPAuditLog(vault_path).append(
        tool=TOOL_NAME,
        args={"report_type": report_type},
        tier_ceiling=privacy_tier_ceiling,
        consumer=consumer,
        created_path=relative_paths[0] if relative_paths else None,
        created_tier=None,
        affected_fragment_ids=[],
    )
    return {
        "status": "ok",
        "tool": TOOL_NAME,
        "tier_ceiling": privacy_tier_ceiling.value,
        "report_type": report_type,
        "report_paths": relative_paths,
    }
