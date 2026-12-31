"""Creek CLI -- command-line interface for the Creek knowledge organization pipeline."""

from __future__ import annotations

import contextlib
import functools
import json
import logging
import os
import re
import shlex
import sys
import textwrap
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Final, Literal, NoReturn, cast, get_args

import httpx
import typer
from rich.console import Console
from rich.markup import escape
from rich.table import Table
from typer.core import TyperGroup

from creek import __version__
from creek._containment import EscapingSymlinkError, assert_source_contained
from creek.author.models import (
    ZERO_EVIDENCE_WARNING,
    has_zero_evidence,
    unjudged_warnings,
)
from creek.classify.privacy_filter import (
    PrivacyTierOverride,
    override_elevates,
    parse_include_tier,
    record_elevated_override,
)
from creek.config import (
    CONFIG_LOAD_FAILURES,
    AIStyleConfig,
    ReatomizeDirection,
    VoiceAudienceWeightingConfig,
    load_vault_config,
)
from creek.consent import ConsentLogUnavailableError, ConsentManager
from creek.generate.mining_similarity import MiningSimilarity
from creek.link.embeddings import (
    EMBEDDINGS_CACHE_DIR,
    EMBEDDINGS_CACHE_FILENAME,
    EmbeddingLinker,
    EmbeddingModelUnavailableError,
)
from creek.models import PrivacyTier
from creek.pipeline import (
    Pipeline,
    PipelineResult,
    RedactionRequiredError,
    SymlinkEscapedSourceError,
    resolve_tier_a_plan,
    resolve_tier_b_plan,
)
from creek.save import SaveTarget
from creek.surface_modes import LINK_METHODS, REPORT_TYPES, nothing_written
from creek.vault.mutations import (
    CONTENT_MUTATION_BUSY_REASON,
    ContentMutationBusyError,
    hold_content_mutation,
)
from creek.vault.stand_in_reset import StandInReport, reset_stand_ins

logger = logging.getLogger(__name__)


if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Mapping, Sequence

    from creek.author.conductor import VoiceClientFactory
    from creek.author.models import AuthoredDraft
    from creek.classify.classify_engine import ClassifySummary
    from creek.classify.prompt import PromptOntology
    from creek.config import CreekConfig, OCRConfig
    from creek.generate.ai_style.model import ScanReport, VoiceFingerprint
    from creek.generate.compost_embedding import CompostExemplar
    from creek.generate.compost_rewrite import CompostRewritePlan
    from creek.generate.compost_scan import CompostScanPlan, CompostScanResult
    from creek.generate.compost_verifier import SupportsVerifyCompost
    from creek.generate.drafts import (
        DraftGenerator,
        DraftLLM,
        DraftLLMFactory,
        OntologyDetector,
        SeedSpec,
    )
    from creek.generate.liminal_judge import LiminalJudgmentRefusedError
    from creek.generate.mining import MiningRunReport
    from creek.generate.mission import MissionResult, MissionSelection
    from creek.generate.voice_judge import VoiceJudge, VoiceJudgmentRefusedError
    from creek.ingest.base import Ingestor
    from creek.ingest.discord_dispatch import DiscordMode
    from creek.ingest.gdrive import DownloadResult
    from creek.ingest.pin_ids import PinResult
    from creek.link.link_engine import LinkSummary
    from creek.link.superseded import SupersededReport
    from creek.models import CompileTargetKind, Frequency, Mode, Phase
    from creek.purge import PurgeEngine, PurgeResult


_CONTENT_BUSY_MESSAGE: Final[str] = (
    f"{CONTENT_MUTATION_BUSY_REASON}: another Creek writer holds this vault; "
    "retry once it finishes."
)
"""What a CLI command prints when the content-mutation lock is held.

``creek ingest`` (#2079), the engine-backed ``creek classify``,
``creek link``, ``creek compile`` and
``creek process`` (#2087), and the ``creek purge`` commands, the
``creek ingest`` vault migrations and the ``creek discord`` exporter and Data
Package paths (#2086) all print it through :func:`_exit_1_when_content_busy`.
Built on the shared reason constant so the CLI and the remote surfaces name the
condition in the same words; it carries no path and no holder identity.
"""

_INCLUDE_TIER_HELP = (
    "Privacy-tier override: open, personal, intimate, or all. "
    "Default policy excludes intimate fragments and replaces personal "
    "bodies with title-only summaries, unless a model on this computer writes "
    "the draft. Elevated values are recorded in "
    "<vault>/00-Creek-Meta/audit/privacy.jsonl."
)

_SKILLS_DEFAULT_CEILING_HINT = (
    "[yellow]Personal and unclassified fragments contribute no exemplars at "
    "the default ceiling; pass --include-tier personal to include them."
    "[/yellow]"
)
"""Static remedy printed after an exemplar-bearing ``creek skills generate``
at the default ceiling.

Static rather than conditional on a survey of what was actually withheld: the
CLI needs no such survey otherwise, and "you would have been told" only
reassures when the line is unconditional. On an unclassified vault every
fragment ranks with ``personal`` (#876), so the default ceiling yields 34 files
of "no qualifying exemplars" placeholders — indistinguishable, without this
line, from a broken command.

The one condition it *is* gated on is ``--signature-only``, where the remedy
would be false rather than merely redundant: that mode emits no exemplars at
any ceiling, so widening the ceiling changes nothing (PR #1286 review).
"""

# ``report`` needs its own wording because the flag runs the other way here
# (#968). Everywhere else ``--include-tier`` *widens* an already-restrictive
# default; on ``report`` an absent flag means **unfiltered**, and the flag
# narrows. That is the same reasoning already written at ``creek compile``
# below: the CLI operator *is* the vault owner, so there is no caller
# declaration to reconcile against and no ceiling to default to. Making an
# absent flag mean ``open`` would silently delete most of an existing
# operator's tag garden — a data-loss bug wearing a privacy fix's costume.
_REPORT_INCLUDE_TIER_HELP = (
    "Privacy-tier ceiling for the report's vault scan: open, personal, "
    "intimate, or all. Omitting the flag leaves the scan unfiltered (the CLI "
    "operator is the vault owner), so this flag NARROWS what the generated "
    "artifact may contain. Elevated values are recorded in "
    "<vault>/00-Creek-Meta/audit/privacy.jsonl."
)


def _parse_include_tier(value: str | None) -> PrivacyTierOverride | None:
    """Parse --include-tier and exit 2 with a clear error on bad values."""
    try:
        return parse_include_tier(value)
    except ValueError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=2) from exc


def _audit_privacy_override_if_needed(
    *,
    vault_path: Path,
    command: str,
    override: PrivacyTierOverride | None,
    fragment_ids: list[str],
) -> None:
    """Append a privacy-override audit entry when *override* elevates."""
    record_elevated_override(
        vault_path=vault_path,
        command=command,
        fragment_ids=fragment_ids,
        operator=_operator_identity(),
        override=override,
    )


class _OneLineOnNoAnswer(TyperGroup):
    """The ``creek`` command, which names a failed model call in one line.

    ``creek draft`` ended in a screen of code when a slow model ran out of time,
    with the setting that helps on the last line of it. A command that has more
    to say about a failed call catches it first.
    """

    def invoke(self, ctx: object) -> object:
        """Run a command, and exit 1 with the reason when a call got no answer."""
        try:
            return super().invoke(cast("typer.Context", ctx))
        except httpx.HTTPError as exc:
            reason = str(exc) or f"The call to the model failed ({type(exc).__name__})."
            typer.secho(reason, fg="red", err=True)
            raise typer.Exit(code=1) from exc


app = typer.Typer(
    name="creek",
    cls=_OneLineOnNoAnswer,
    help="Gather, sort, and connect your own writing into an Obsidian vault.",
)
clean_app = typer.Typer(name="clean", help="Vault hygiene commands")
purge_app = typer.Typer(
    name="purge",
    help="Right-to-be-forgotten deletion operations",
)
skills_app = typer.Typer(
    name="skills",
    help="Voice Skill Tree generation and schema-skill template sync.",
)
compost_app = typer.Typer(
    name="compost",
    help="Find ideas that have gone quiet and file them as compost.",
)


def _print_version(requested: bool) -> None:
    """Print Creek's version and stop, when ``--version`` was given.

    Args:
        requested: Whether the flag was on the command line.

    Raises:
        typer.Exit: With code ``0``, once the version is printed.
    """
    if requested:
        typer.echo(f"creek {__version__}")
        raise typer.Exit


@app.callback()
def _root(
    _version: bool = typer.Option(
        False,
        "--version",
        help="Show Creek's version and exit.",
        callback=_print_version,
        is_eager=True,
    ),
) -> None:
    """Gather, sort, and connect your own writing into an Obsidian vault."""


app.add_typer(clean_app, name="clean")
app.add_typer(purge_app, name="purge")
app.add_typer(skills_app, name="skills")
app.add_typer(compost_app, name="compost")
console = Console()

_SOURCE_COVERAGE_SAMPLE: Final[int] = 10
"""How many unclaimed source paths ``creek process`` lists.

The full list lives on :class:`~creek.pipeline.PipelineResult`; the
summary only samples it so a large source tree cannot bury the rest of
the report.
"""

_CRON_NOTICE_WIDTH: Final[int] = 74
"""Wrap width for the ``--install-schedule`` cron-refusal prose.

Wrapped here rather than by the console so every line keeps its ``#``
comment marker: the block is meant to be read as one commented note, and
a console-folded continuation line would lose the marker. 74 plus the
four-character indent stays inside Rich's 80-column default.
"""


def _consent_log_dir(vault_path: Path) -> Path:
    """Resolve the canonical consent log directory beneath a vault.

    Args:
        vault_path: Vault root.

    Returns:
        Path to ``<vault>/00-Creek-Meta/Processing-Log``.
    """
    return vault_path / "00-Creek-Meta" / "Processing-Log"


_OPERATOR_IDENTITY_MAX_LEN = 64
"""Cap on the operator identity recorded in the consent log.

Adversaries with control of ``USER``/``USERNAME`` (e.g. a misconfigured
CI runner) could otherwise inject arbitrary text into the audit
record. Truncating to a reasonable length and filtering to a safe
character set bounds the blast radius without preventing legitimate
unicode usernames.
"""

_OPERATOR_IDENTITY_ALLOWED_CHARS = re.compile(r"[^\w.@+\- ]")
"""Characters stripped from the raw env-var value before logging."""


def _operator_identity() -> str:
    """Return a best-effort, sanitised identity string for the operator.

    Reads ``USER`` then ``USERNAME`` from the environment, strips
    control characters and metacharacters that have no place in an
    audit log entry, truncates to
    :data:`_OPERATOR_IDENTITY_MAX_LEN` characters, and falls back to
    ``"cli"`` when the result is empty.

    Returns:
        Identity string suitable for stamping on a consent record.
    """
    raw = os.environ.get("USER") or os.environ.get("USERNAME") or ""
    cleaned = _OPERATOR_IDENTITY_ALLOWED_CHARS.sub("", raw).strip()
    if not cleaned:
        return "cli"
    return cleaned[:_OPERATOR_IDENTITY_MAX_LEN]


def _format_summary(file_count: int, size_bytes: int) -> str:
    """Render a human-readable size summary for the consent prompt.

    Args:
        file_count: Number of files in the source.
        size_bytes: Aggregate size of those files in bytes.

    Returns:
        A short ``"<N> files, <X> MB"`` style description.
    """
    mb = size_bytes / (1024 * 1024)
    return f"{file_count} file(s), {mb:.1f} MB"


def _gate_consent_unguarded(
    *,
    source_path: Path,
    vault_path: Path,
    source_type: str,
    assume_yes: bool,
) -> ConsentManager:
    """Prompt for, or auto-grant, consent for processing *source_path*.

    Returns a :class:`ConsentManager` that the pipeline can consult.
    First-time sources display a short summary and require explicit
    confirmation. Non-interactive callers must pass ``--yes``; the
    bypass is recorded as a consent grant with an ``assume_yes``
    operator marker so it can be audited later.

    Args:
        source_path: Source directory the operator wants to ingest.
        vault_path: Vault path used to locate the consent log.
        source_type: Source identifier for the consent record (e.g.
            ``"pipeline"``, ``"markdown"``).
        assume_yes: When ``True``, skip the interactive prompt.

    Returns:
        A :class:`ConsentManager` rooted at the vault's processing log.

    Raises:
        typer.Exit: With code ``1`` when the operator declines, or
            when consent has not been recorded and the caller is
            non-interactive without ``--yes``. With code ``2`` when
            *source_path* does not exist.
        ConsentLogUnavailableError: Propagated from the consent-log
            read (``check_consent``) or write (``record_consent``)
            when the log cannot be read or safely set aside. This
            function deliberately does not handle it; the
            :func:`_gate_consent` wrapper turns it into a legible
            refusal so an unreadable log can never be mistaken for a
            source the operator simply never approved.
    """
    log_dir = _consent_log_dir(vault_path)
    manager = ConsentManager(log_dir=log_dir)

    if manager.check_consent(source_type, str(source_path)):
        return manager

    if not source_path.exists():
        console.print(f"[red]Source path not found: {source_path}[/red]")
        raise typer.Exit(code=2)

    summary = manager.get_source_summary(source_path, exclusions=[])
    console.print(f"[bold]First time processing {source_path}.[/bold]")
    console.print(
        f"Found: {_format_summary(summary.file_count, summary.total_size_bytes)}."
    )
    if summary.sample_filenames:
        sample = ", ".join(summary.sample_filenames[:5])
        console.print(f"Sample: {sample}")

    if assume_yes:
        manager.record_consent(
            source_type=source_type,
            source_path=str(source_path),
            file_count=summary.file_count,
            exclusions=[],
            operator=f"{_operator_identity()} (assume_yes)",
        )
        console.print(
            "[yellow]Consent auto-granted via --yes; recorded in consent log.[/yellow]",
        )
        return manager

    if not _is_interactive():
        console.print(
            "[red]Non-interactive shell and consent not on file. "
            "Re-run with --yes or run interactively to record consent.[/red]",
        )
        raise typer.Exit(code=1)

    if not typer.confirm("Proceed?", default=False):
        console.print("[yellow]Consent declined; aborting.[/yellow]")
        raise typer.Exit(code=1)

    manager.record_consent(
        source_type=source_type,
        source_path=str(source_path),
        file_count=summary.file_count,
        exclusions=[],
        operator=_operator_identity(),
    )
    console.print("[green]Consent recorded.[/green]")
    return manager


def _gate_consent(
    *,
    source_path: Path,
    vault_path: Path,
    source_type: str,
    assume_yes: bool,
) -> ConsentManager:
    """Run the consent gate, refusing outright if the log is unreadable.

    Thin guard around :func:`_gate_consent_unguarded`. A single handler
    here covers every consent-log touch in that function — the
    ``check_consent`` read and both ``record_consent`` writes — so the
    gate's own branching stays within the complexity budget. It is
    narrow on purpose: only :class:`ConsentLogUnavailableError` is
    caught, leaving an unrelated ``OSError`` (e.g. from the source
    summary's directory walk) free to propagate.

    An unreadable consent log is not the same fact as an ungranted
    source, and must not be reported as one. Exit code ``1`` marks the
    refusal; code ``2`` stays reserved for usage errors such as a
    missing source path.

    Args:
        source_path: Source directory the operator wants to ingest.
        vault_path: Vault path used to locate the consent log.
        source_type: Source identifier for the consent record (e.g.
            ``"pipeline"``, ``"markdown"``).
        assume_yes: When ``True``, skip the interactive prompt.

    Returns:
        A :class:`ConsentManager` rooted at the vault's processing log.

    Raises:
        typer.Exit: With code ``1`` when the consent log cannot be read
            or written, and (passed through from the wrapped gate) when
            the operator declines or the caller is non-interactive
            without ``--yes``; with code ``2`` when *source_path* does
            not exist.
    """
    try:
        manager = _gate_consent_unguarded(
            source_path=source_path,
            vault_path=vault_path,
            source_type=source_type,
            assume_yes=assume_yes,
        )
    except ConsentLogUnavailableError as exc:
        console.print(f"[red]Consent log unavailable: {exc}[/red]")
        console.print(
            "[red]Refusing to proceed: the consent record could not be read, "
            "so this run cannot tell an ungranted source from a destroyed "
            "record.[/red]"
        )
        raise typer.Exit(code=1) from exc
    return manager


def _is_interactive() -> bool:
    """Return ``True`` when stdin appears to be attached to a TTY.

    The CliRunner used in tests reports stdin as a non-TTY; tests
    therefore use ``--yes`` or ``input=`` to drive prompts. Returning
    ``False`` here prevents ``typer.confirm`` from looping forever in
    pipeline-driven invocations.

    Returns:
        ``True`` when stdin is a terminal.
    """
    try:
        return bool(sys.stdin.isatty())
    except (AttributeError, ValueError):
        return False


def _resolve_ingestor(type_name: str) -> type[Ingestor]:
    """Look up an ingestor class by registry key, exiting on miss.

    Args:
        type_name: Registry key (e.g. ``"markdown"``, ``"claude"``).

    Returns:
        The matching :class:`~creek.ingest.base.Ingestor` subclass.

    Raises:
        typer.Exit: With code ``2`` when *type_name* is unknown.
    """
    from creek.ingest import INGESTOR_REGISTRY

    cls = INGESTOR_REGISTRY.get(type_name)
    if cls is None:
        known = ", ".join(sorted(INGESTOR_REGISTRY.keys()))
        if type_name == "gdrive":
            # ARCH-001: gdrive is a downloader, not an ingestor. Direct
            # the operator to the two-stage flow rather than failing
            # with a generic "unknown type" message.
            console.print(
                "[red]gdrive is a downloader, not an ingestor. Run "
                "[bold]creek gdrive --download --staging <dir>[/bold] to mirror "
                "Drive files locally, then point the appropriate ingestor at "
                "the staging directory (e.g. [bold]creek ingest --type document "
                "--input <dir>[/bold] for .docx / .pdf files).[/red]",
            )
        else:
            console.print(
                f"[red]Unknown ingestor type {type_name!r}. Known types: {known}[/red]",
            )
        raise typer.Exit(code=2)
    return cls


def _parse_since_arg(text: str) -> datetime:
    """Parse a ``--since`` argument as an ISO timestamp or a duration (#677).

    Accepts an ISO-8601 timestamp (e.g. ``2026-06-25T00:00:00``, as the ledger
    records ``last_seen``) or a ``creek lint``-style duration (``7d``, ``1w``,
    ``1mo``). Naive ISO timestamps are treated as UTC. Exits with code 2 on an
    unparseable value.
    """
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        from creek.lint import parse_since  # public re-export of runner.parse_since

        try:
            return parse_since(text)
        except ValueError as exc:
            console.print(
                f"[red]Invalid --since {text!r}: expected an ISO timestamp "
                "(2026-06-25T00:00:00) or a duration (7d, 1w, 1mo).[/red]",
            )
            raise typer.Exit(code=2) from exc
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def _print_advisory(message: str) -> None:
    """Show one operator advisory on the console, as it is detected (#1329).

    Advisories go to the same stdout console as every other advisory the
    surrounding command prints, rather than to stderr: these commands' output
    is human prose, not data on a pipe, and an advisory routed to a stream
    none of its neighbours use is one an operator can lose.

    The exit code is deliberately left alone. An advisory reports vault state
    that will cause trouble later, not a failure of this run — and
    ``creek sync`` shares the ingest path, so escalating would turn every
    scheduled pass over an un-migrated vault into a hard failure.

    ``escape`` and ``soft_wrap=True`` are load-bearing for the same reasons as
    in :func:`_print_pin_findings`: the text carries paths and commands the
    operator is meant to read or copy, and rich would otherwise be free to
    wrap them across lines (or read a bracketed path as markup — a paradox
    advisory names ``[[wikilink]]`` literally).

    Args:
        message: The advisory text from the pipeline that detected it.
    """
    console.print(f"[yellow]{escape(message)}[/yellow]", soft_wrap=True)


@contextlib.contextmanager
def _exit_1_when_content_busy() -> Iterator[None]:
    """Turn a busy vault into one line and exit 1 (#2079, #2087).

    Wraps every CLI command that takes the content-mutation lock, directly
    (``creek ingest`` and its vault migrations, the ``creek purge`` commands,
    via :func:`_hold_content_or_exit_1` where they take it themselves) or
    through code that holds it (``creek classify``, ``creek link``,
    ``creek compile``, ``creek process``, and the
    ``creek discord`` exporter and Data Package paths). Contention is an
    ordinary operational outcome — a ``creek classify`` pass or a remote
    journal write holds the vault — so it is a message naming the reason and a
    retry, never a traceback. Only
    :class:`~creek.vault.mutations.ContentMutationBusyError` is translated;
    a lock timeout raised *under* the hold propagates as itself.

    The busy hold itself wrote nothing, but the block may have: ``creek
    process`` can meet the lock at its link stage after its stages 2-4 wrote.
    Every command wrapped here is idempotent, so the retry the message asks
    for converges either way.

    Yields:
        Nothing. The block runs the command's locked work.

    Raises:
        typer.Exit: With code ``1`` when the content-mutation lock stayed
            held past the bounded wait.
    """
    try:
        yield
    except ContentMutationBusyError as exc:
        console.print(f"[red]{_CONTENT_BUSY_MESSAGE}[/red]")
        raise typer.Exit(code=1) from exc


@contextlib.contextmanager
def _hold_content_or_exit_1(vault_path: Path) -> Iterator[None]:
    """Hold *vault_path*'s content-mutation lock, or exit 1 when it is busy (#2086).

    For a CLI command whose writer is lock-free by design and so must take
    the boundary itself — the ``creek purge`` commands around
    :class:`~creek.purge.engine.PurgeEngine`, and the ``creek ingest``
    vault migrations. Contention goes through the one translator,
    :func:`_exit_1_when_content_busy`; a lock timeout raised under the hold
    propagates as itself.

    Callers validate the vault first: acquiring the lock creates
    ``00-Creek-Meta/locks/`` and a mistyped ``--vault`` must not gain one.
    Nothing that waits on a human — a confirmation prompt, the ``purge vault``
    path phrase — may run inside the block, or an operator reading it would
    stall every other writer for as long as they read.

    Args:
        vault_path: Root of the vault the block mutates.

    Yields:
        Nothing. The block runs with the lock held.

    Raises:
        typer.Exit: With code ``1`` when the lock stayed held elsewhere past
            the bounded wait; the block never ran.
    """
    with _exit_1_when_content_busy(), hold_content_mutation(vault_path):
        yield


def _print_ingest_warning(message: str) -> None:
    """Show one ingest advisory to the operator, as it is detected (#1329).

    Args:
        message: The advisory text from the ingest pipeline.
    """
    _print_advisory(message)


def _run_ingest(
    *,
    ingestor_cls: type[Ingestor],
    source_type: str,
    input_path: Path,
    vault_path: Path,
    reclassify_threshold: float = 0.0,
    print_summary: bool = False,
    since: datetime | None = None,
    incremental: bool = False,
    ocr: OCRConfig | None = None,
    encodings: Mapping[Path, str] | None = None,
    privacy_tier: PrivacyTier | None = None,
) -> tuple[int, list[str], int]:
    """Run a single ingestor and persist its output to the vault.

    Args:
        ingestor_cls: Concrete :class:`Ingestor` subclass to run.
        source_type: Registry key, used to prefix error messages.
        input_path: Source directory or file to ingest.
        vault_path: Vault root for :class:`VaultWriter`.
        reclassify_threshold: Body-similarity floor below which a materially
            edited mutable unit is flagged for re-classification (#675). ``0.0``
            (the default, used by tests/internal callers) always preserves.
        print_summary: When ``True``, print a created/updated/tombed summary
            line (the ``creek ingest`` surface; #675).
        since: Incremental cutoff (#677). When set, only units newer than this
            timestamp are processed; older units are skipped.
        incremental: Ledger-driven incremental mode (#677). When ``True`` and
            *since* is ``None``, units whose ledger content-hash is unchanged
            are skipped. Ignored for sources without a ledger.
        ocr: The vault's ``ocr`` block (#1517), forwarded so ``ocr.enabled``,
            ``ocr.engine``, ``ocr.languages`` and ``ocr.min_confidence``
            reach the OCR that actually runs. ``None`` keeps an ingestor on
            its own defaults.
        encodings: The CSV encodings the owner named (#1610).
        privacy_tier: The tier the whole import is marked as, or ``None``.

    Returns:
        Tuple of ``(written_count, errors, discovered)`` where ``errors`` is a
        list of human-readable strings prefixed with ``[<source_type>]`` and
        ``discovered`` is how many inputs the ingestor's ``discover()`` found.

        Operator advisories are **not** in this tuple. They are printed by
        :func:`_print_ingest_warning` the moment the pipeline detects them, so
        every caller of this helper surfaces them without having to remember
        to — which is what went wrong when the un-pinned-vault advisory was
        left to a return value nobody read (#1329).

        The whole ``run_ingest`` call runs inside the vault content-mutation
        lock (#2079), so classify and link never load a snapshot this ingest
        is still writing. The vault is validated first: the lock's directory
        is created on acquisition, and a mistyped ``--vault`` must not gain
        one.

    Raises:
        typer.Exit: With code ``1`` when the vault cannot be opened.
        ContentMutationBusyError: When another writer held the content lock
            past the bounded wait. Not translated here, because the two callers
            answer it differently: ``creek ingest`` exits 1, while
            ``creek sync`` records it against the source and carries on so
            ``last-run.json`` is still written.
    """
    from creek.ingest.images import OcrConfigError
    from creek.ingest.pipeline import run_ingest
    from creek.vault.writer import require_vault_layout

    try:
        require_vault_layout(vault_path)
        with hold_content_mutation(vault_path):
            result = run_ingest(
                ingestor_cls=ingestor_cls,
                source_type=source_type,
                input_path=input_path,
                vault_path=vault_path,
                reclassify_threshold=reclassify_threshold,
                since=since,
                incremental=incremental,
                ocr=ocr,
                encodings=encodings,
                privacy_tier=privacy_tier,
                on_warning=_print_ingest_warning,
            )
    except FileNotFoundError as exc:
        console.print(f"[red]Vault unavailable: {exc}[/red]")
        raise typer.Exit(code=1) from exc
    except EscapingSymlinkError as exc:
        console.print(f"[red]Symlink containment: {exc}[/red]")
        raise typer.Exit(code=1) from exc
    except OcrConfigError as exc:
        # Exit 2, the CLI's "your input was wrong" code, not 1: an unknown
        # `ocr.engine` or an empty `ocr.languages` is a config the operator
        # can fix in one edit, and #1517 exists precisely because a bad value
        # there used to be absorbed in silence.
        console.print(f"[red]OCR configuration: {exc}[/red]")
        raise typer.Exit(code=2) from exc

    if print_summary:
        # `unchanged` is printed beside the others, not appended after them
        # (#1482). Without it the four numbers could all read zero on a run
        # that wrote fragments, directly above "Ingested N fragment(s)." --
        # `written` counts every successful write, and an unchanged write is
        # still a write. The invariant the operator can now check by eye is
        # `written == created + updated + unchanged`.
        console.print(
            f"[dim]Ingest summary: {result.created} created, "
            f"{result.updated} updated, {result.unchanged} unchanged, "
            f"{result.tombed} tombed, {result.skipped} skipped[/dim]",
        )
    return result.written, result.errors, result.discovered


def _assert_ingest_source_contained(source_path: Path) -> None:
    """Refuse a source that links out of itself, before anything reads it.

    Translates :class:`creek._containment.EscapingSymlinkError` into the
    CLI's refusal idiom so a handler can call the gate early — above
    ``_gate_consent`` — without letting a traceback reach the operator.

    **Every** ``_gate_consent`` caller must call this first, and it is not
    redundant with the gate inside ``Ingestor.ingest``. The consent prompt
    runs ``creek/consent.py::build_source_summary``, which walks
    ``rglob("*")`` and ``stat()``s every entry — following an escaping link
    and folding out-of-tree file counts and byte totals into the very
    summary the operator is asked to approve. When ``--source`` is itself a
    link to an outside directory, that walk enumerates the target directly
    and prints real out-of-tree *filenames* in the ``Sample:`` line. Under
    ``--yes`` the inflated ``file_count`` is then written into the consent
    log, so the leak outlives the process and a later run reads the record
    back and skips the prompt. A guard that sits only downstream blocks the
    write and still performs that out-of-root read first (#1294).

    Args:
        source_path: The ``--input`` / ``--source`` path exactly as the
            operator gave it.

    Raises:
        typer.Exit: With code ``1`` when *source_path* is, or contains, a
            symlink whose target resolves outside it.
    """
    try:
        assert_source_contained(source_path)
    except EscapingSymlinkError as exc:
        console.print(f"[red]Symlink containment: {exc}[/red]")
        raise typer.Exit(code=1) from exc


def _describe_unread_inputs(
    *, source_path: Path, source_type: str, label: str
) -> str | None:
    """Say what the input tree held and what this ingestor would have read.

    Runs :func:`creek.consent.build_source_summary` — the *same* scanner the
    consent preflight shows the operator — so the count in this advisory and
    the count in "Found: N file(s)" can never be two different questions
    (#1574). It is called only on the path where nothing was discovered and
    nothing was written, so a healthy run never pays for the walk. The
    preflight itself cannot be reused: ``_gate_consent_unguarded`` returns
    above ``get_source_summary`` once consent is recorded, so on every run
    after the first there is no preflight number to reconcile against.

    Args:
        source_path: The ``--input`` / ``--source`` path, exactly as given.
        source_type: Registry key of the ingestor that read nothing.
        label: What to call the run in the message (see
            :func:`_warn_if_discovered_but_empty`).

    Returns:
        The operator-facing advisory, or ``None`` when the source genuinely
        held no files — an empty directory is not a silent rejection, and
        #595's "nothing discovered, nothing to say" case must stay silent.
    """
    from creek.consent import build_source_summary
    from creek.ingest import INGESTOR_INPUT_EXPECTATIONS

    summary = build_source_summary(source_path, [])
    if summary.file_count == 0:
        return None
    expectation = INGESTOR_INPUT_EXPECTATIONS.get(source_type)
    lines = [
        f"[yellow]WARNING: {label} saw {summary.file_count} file(s) under "
        f"{escape(str(source_path))} but discovered 0 input(s) — none of them "
        "is a file this ingestor reads.[/yellow]",
    ]
    if expectation is not None:
        lines.append(f"[dim]  {source_type} reads {escape(expectation)}.[/dim]")
    present = ", ".join(escape(name) for name in summary.sample_filenames)
    # The summary samples at most ten names. Saying so is the difference
    # between a list and a claim: an operator shown ten of five hundred
    # filenames with no marker reads it as the whole population and concludes
    # the other 490 were fine.
    withheld = summary.file_count - len(summary.sample_filenames)
    if withheld > 0:
        present = f"{present}, and {withheld} more"
    lines.append(f"[dim]  Present but not read: {present}[/dim]")
    return "\n".join(lines)


def _warn_if_discovered_but_empty(
    *,
    written: int,
    discovered: int,
    source_type: str,
    strict: bool,
    label: str | None = None,
    source_path: Path | None = None,
) -> None:
    """Warn (and optionally exit non-zero) when inputs produced 0 fragments.

    Two silences, one symptom. The first is #595's: ``discover()`` found
    inputs but none *parsed*, signalling an unrecognized format. The second
    is #1574's: ``discover()`` found nothing at all, yet the source was not
    empty — the consent preflight's ``rglob("*")`` counted files the
    ingestor's own filter rejected wholesale, and this function returned
    above its raise on ``discovered == 0`` and let ``--strict`` report
    success. Nine of the eleven registered ingestors reach that shape from a
    file an operator would plausibly point their ``--type`` at.

    A genuinely empty source stays silent under both arms, which is what
    keeps #595's "no inputs, no false alarm" rule intact: the second arm
    fires on *files present*, never on ``discovered == 0`` alone.

    Args:
        written: Fragments the ingest actually produced.
        discovered: Inputs ``discover()`` found.
        source_type: The ingestor type the run used.
        strict: Whether to turn the warning into a non-zero exit.
        label: What to call the run in the message, defaulting to
            *source_type*. ``creek sync`` needs this because
            :func:`creek.pipeline.sync_ingest_type` maps ``journal ->
            markdown`` and ``essays -> substack``, so a line built from the
            ingestor type alone announces "discovered 2 substack input(s)" —
            a word that appears in neither the operator's ``sync.sources``
            toggles nor the scheduler's argv, and unattributable to any one
            source when a tick runs several.
        source_path: The source the run read, enabling the second arm. A
            caller that cannot name one (there is none today) keeps exactly
            the #595 behaviour rather than guessing.

    Raises:
        typer.Exit: With code ``1`` when *strict* and either condition holds.
    """
    if written > 0:
        return
    named = label or source_type
    if discovered > 0:
        console.print(
            f"[yellow]WARNING: discovered {discovered} {named} "
            "input(s) but produced 0 fragments — the export format may be "
            "unrecognized.[/yellow]",
        )
    else:
        if source_path is None:
            return
        message = _describe_unread_inputs(
            source_path=source_path, source_type=source_type, label=named
        )
        if message is None:
            return
        console.print(message)
    if strict:
        raise typer.Exit(code=1)


def _guard_vault_path(vault: Path, allow_in_repo: bool) -> None:
    """Refuse vault paths inside a git repo unless ``--allow-in-repo`` (FEAT-019)."""
    from creek.scaffold import find_enclosing_git_repo

    enclosing = find_enclosing_git_repo(vault)
    if enclosing is None:
        return
    if not allow_in_repo:
        console.print(
            f"[red]{vault} is inside a git repository ({enclosing}). "
            "Personal vault data should not be version-controlled. "
            "Pass --allow-in-repo to override.[/red]",
        )
        raise typer.Exit(code=1)
    console.print(
        f"[yellow]Warning: {vault} is inside a git repository "
        f"({enclosing}). Personal data committed here will be tracked. "
        "Proceeding under --allow-in-repo.[/yellow]",
    )


def _print_skill_drift_refusal(
    labels: Sequence[str],
    *,
    verb: str,
    remedy: str,
    whole_deployment: bool,
) -> None:
    """Explain a refused canonical-skill deployment and the way past it.

    ``creek skills sync`` and ``creek init`` reach the same destructive
    primitive, so they owe the operator the same explanation (issue
    #1306). Each label gets its own line: Rich hard-wraps at the console
    width, and a path folded across a wrap is both unreadable and
    unsearchable. The labels are vault-relative on purpose — the bare
    filename this used to print could not tell
    ``mediums/essay.MEDIUM.md`` apart from a top-level skill.

    Both the verb and the suggested command are supplied by the caller
    rather than derived here. Printing a fixed menu of escapes is how a
    refusal ends up advising ``--refresh`` to someone who never typed
    it — which for a plain ``creek init`` would also skip seeding
    ``creek_config.yaml``, so the "fix" would quietly do less than the
    command it replaced.

    Args:
        labels: Vault-relative paths of the drifted files, as
            ``creek.scaffold.DriftedSkillsError.labels`` renders them.
            Plain strings so this module needs no import of the
            exception type (``creek.scaffold`` is imported lazily inside
            the commands that use it).
        verb: What this invocation was trying to do, for the first line.
        remedy: The exact command to re-run, already ``--force``-bearing
            and matching the flags the operator actually passed.
        whole_deployment: Whether the refusal aborted more than the skill
            tree. An explicit flag, not a test on *verb*: what the
            operator is told must not depend on how a word was spelled.
    """
    console.print(
        f"[red]Refusing to {verb}: local changes detected in "
        f"{len(labels)} skill file(s):[/red]",
        highlight=False,
    )
    for label in labels:
        console.print(f"[red]  - {escape(label)}[/red]", highlight=False)
    if whole_deployment:
        # A drifted skill aborts the *whole* canonical deployment, not
        # just the skill tree. Say so, or the operator is left guessing
        # whether the ontology spec and AGENTS.md landed.
        console.print(
            "[red]Nothing at all was deployed: no folders, no ontology "
            "spec, no AGENTS.md.[/red]",
            highlight=False,
        )
    console.print(
        "[yellow]Revert the edit, or re-run to overwrite it:\n"
        f"  {escape(remedy)}[/yellow]",
        highlight=False,
    )
    console.print(
        "[dim]--force keeps your version alongside the canonical file as "
        "<name>.bak, replacing anything already at that path; a later "
        "--force overwrites it again.[/dim]",
        highlight=False,
    )


@app.command()
def init(
    vault: Path = typer.Option(..., "--vault", help="Vault root to initialise"),
    force: bool = typer.Option(
        False,
        "--force",
        help=(
            "Overwrite an existing creek_config.yaml, and overwrite "
            "locally-modified canonical skill files (your version is kept "
            "alongside as <name>.bak; a later --force overwrites that "
            "backup)."
        ),
    ),
    refresh: bool = typer.Option(
        False,
        "--refresh",
        help=(
            "Re-copy canonical material (folder scaffold, ontology spec, "
            "AGENTS.md, schema skills, medium contracts) into an existing "
            "vault without seeding a fresh creek_config.yaml. AGENTS.md is "
            "always overwritten; a locally-edited skill or medium contract "
            "makes the command refuse unless --force. User content "
            "elsewhere in the vault is untouched."
        ),
    ),
    allow_in_repo: bool = typer.Option(
        False,
        "--allow-in-repo",
        help=(
            "Allow scaffolding inside a git repository. Off by default "
            "to protect against accidental version-control of personal "
            "vault data."
        ),
    ),
) -> None:
    """Scaffold a Creek vault at ``--vault <path>``.

    Materialises the canonical folder topology, copies the ontology
    spec, AGENTS.md, and the schema-skill tree into the user-chosen
    vault, then writes a starter ``creek_config.yaml`` so the operator
    can edit a real file with their own privacy / redaction / cleaning
    decisions before any ingestion runs.

    The user's vault lives wherever they want it (default suggestion:
    ``~/Obsidian/Creek-Vault/``). It is NEVER inside this repository.
    By default ``creek init`` refuses to scaffold inside a git repo;
    pass ``--allow-in-repo`` to override.

    Every run — with or without ``--refresh`` — restores the canonical
    material: the folder scaffold, the ontology spec, ``AGENTS.md``, the
    schema skills and the medium contracts. ``AGENTS.md`` is *always*
    overwritten; it is the machine-facing agent contract, not
    operator-authored content. A locally-edited skill or medium contract
    makes the command refuse outright — deploying nothing — unless
    ``--force`` is passed, which keeps the operator's bytes alongside as
    ``<name>.bak``. ``--refresh`` differs from a plain run only in that
    it leaves ``creek_config.yaml`` alone instead of seeding a fresh
    one. User content elsewhere in the vault is never touched.
    """
    from creek.config import generate_default_config
    from creek.scaffold import DriftedSkillsError, deploy_canonical

    _guard_vault_path(vault, allow_in_repo)

    config_dir = vault / "00-Creek-Meta"
    config_path = config_dir / "creek_config.yaml"

    if not refresh and config_path.exists() and not force:
        console.print(
            f"[yellow]{config_path} already exists; pass --force to "
            "overwrite or --refresh to update canonical templates only.[/yellow]",
        )
        raise typer.Exit(code=1)

    try:
        result = deploy_canonical(vault, force=force)
    except DriftedSkillsError as exc:
        # Name the invocation the operator actually made. A plain ``creek
        # init`` can reach here too (existing skills, deleted config), and
        # telling that operator to re-run with ``--refresh`` would skip the
        # ``generate_default_config`` step they were owed.
        refresh_flag = " --refresh" if refresh else ""
        _print_skill_drift_refusal(
            exc.labels,
            verb="refresh" if refresh else "initialise",
            remedy=f"creek init --vault {vault}{refresh_flag} --force",
            whole_deployment=True,
        )
        raise typer.Exit(code=1) from exc

    if not refresh:
        generate_default_config(config_path)
        console.print(
            f"[bold green]Vault scaffolded at {vault}.[/bold green] "
            f"(folders ensured: {result.folders_ensured}, "
            f"skills: {result.skills_synced})",
        )
        console.print(
            "[dim]Edit [bold]<vault>/00-Creek-Meta/creek_config.yaml[/bold] "
            "before running [bold]creek process[/bold] — the defaults are "
            "intentionally cautious.[/dim]",
        )
    else:
        console.print(
            f"[bold green]Refreshed canonical templates in {vault}.[/bold green] "
            f"(skills: {result.skills_synced})",
        )


@app.command()
def doctor(
    vault: Path | None = typer.Option(
        None, "--vault", help="Vault to check. Leave out to check the install only."
    ),
) -> None:
    """Check that Creek works on this computer, and say how to fix what doesn't.

    Checks the install, then with ``--vault`` the vault, its settings, the AI
    model they name, and whether an assistant such as Claude Desktop can start
    Creek and find the vault. No note is sent anywhere.
    """
    from creek.doctor import print_checks, run_checks

    checks = run_checks(vault)
    print_checks(checks, typer.echo)
    if not all(check.ok for check in checks):
        raise typer.Exit(code=1)


def _sync_state_path(vault_path: Path) -> Path:
    """Return the sync last-run state file path."""
    return vault_path / "00-Creek-Meta" / "State" / "sync" / "last-run.json"


_MAX_RECORDED_FAILURES: Final = 5
"""How many failure lines per source ``last-run.json`` stores.

A revoked token or a quota wall fails *every* file in the folder, and this
file is rewritten inside the operator's vault on every tick. The recorded
``failure_count`` therefore stays exact — the number is never a lie — while
the stored lines are a bounded sample.
"""


@dataclass(frozen=True)
class SourceRunRecord:
    """What one Tier-A source did this tick, beyond how much it ingested.

    An ``ingested`` of zero is what a healthy quiet tick and a totally failed
    one both look like, which is the whole of #1372. The failures are
    already-rendered operator-readable strings rather than exceptions: they
    are printed, JSON-serialised into ``last-run.json``, and read back by
    ``creek sync --status``.

    Attributes:
        ingested: Fragments this source's ingest step wrote.
        failures: One line per advisory the tick produced for this source,
            each naming the step it came from (``pull:``, ``ingest:``,
            ``skipped:``) so the operator knows where to look.
    """

    ingested: int = 0
    failures: tuple[str, ...] = ()


@dataclass(frozen=True)
class SyncTickOutcome:
    """What one sync tick did, as ``last-run.json`` records it (#2087).

    Attributes:
        records: Per-source records for a real Tier-A run, else ``None``
            (a dry run, or Tier B, which touches no single source).
        skipped_steps: One line per global step — classify or link — that
            met content-lock contention and did not run, in tick order.
    """

    records: dict[str, SourceRunRecord] | None = None
    skipped_steps: tuple[str, ...] = ()


def _write_sync_state(
    vault_path: Path,
    tier: str,
    *,
    dry_run: bool,
    source_records: dict[str, SourceRunRecord] | None = None,
    skipped_steps: Sequence[str] = (),
) -> dict[str, object] | None:
    """Write the sync last-run state, returning the prior state if any (#676).

    Keeps the #676 top-level keys (``tier``/``at``/``dry_run``) and adds a
    backward-compatible per-source ``sources`` block (#680): each enabled source
    records its last ``{tier, at, ingested}``. Sources untouched by this run
    keep their prior entry, so ``--status`` always reflects the latest run of
    each source.

    Each touched source additionally records ``failures`` (a sample, capped at
    :data:`_MAX_RECORDED_FAILURES`) and the exact ``failure_count`` (#1372).
    Both keys are additive: every ``last-run.json`` already on disk predates
    them, so readers must treat them as optional. A whole per-source entry is
    assigned rather than merged into, so a clean re-run of a source clears the
    failures it recorded last tick instead of accumulating them forever.

    The top-level ``skipped_steps`` list (#2087) names each global step —
    ``"classify skipped: vault content mutation busy"``, say — that met
    content-lock contention this tick. It is rewritten on every tick, ``[]``
    on a clean one, because it describes this tick and not a source's
    history. It is additive too: files written before #2087 lack it.

    Args:
        vault_path: Vault root whose ``last-run.json`` is written.
        tier: The tier this tick ran, ``"A"`` or ``"B"``.
        dry_run: Whether the tick only echoed its plan.
        source_records: What each touched source did, or ``None``.
        skipped_steps: The global steps contention skipped, in tick order.

    Returns:
        The prior state when one was readable, else ``None``.
    """
    state_path = _sync_state_path(vault_path)
    prior: dict[str, object] | None = None
    if state_path.exists():
        try:
            loaded = json.loads(state_path.read_text(encoding="utf-8"))
            prior = loaded if isinstance(loaded, dict) else None
        except (OSError, json.JSONDecodeError):
            prior = None
    now = datetime.now(UTC).isoformat()
    prior_sources = prior.get("sources", {}) if isinstance(prior, dict) else {}
    # Guard against a corrupted file where "sources" is not a dict.
    sources = dict(prior_sources) if isinstance(prior_sources, dict) else {}
    for name, record in (source_records or {}).items():
        sources[name] = {
            "tier": tier,
            "at": now,
            "ingested": record.ingested,
            "failures": list(record.failures[:_MAX_RECORDED_FAILURES]),
            "failure_count": len(record.failures),
        }
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state = {
        "tier": tier,
        "at": now,
        "dry_run": dry_run,
        "sources": sources,
        "skipped_steps": list(skipped_steps),
    }
    state_path.write_text(json.dumps(state, indent=2), encoding="utf-8")
    return prior


def _status_row(name: str, entry: object) -> tuple[str, ...]:
    """Build one ``--status`` table row for source *name* from its entry.

    ``last-run.json`` is plain JSON in a folder the operator can open and
    edit, so every read here is defensive in the same way the surrounding
    reader already is: a non-dict entry, a missing key, or a hand-mangled
    ``"failure_count": "nope"`` degrades the cell rather than killing the
    table an operator opened *because* they suspect something is wrong.

    The count falls back to the length of ``failures`` before it falls back
    to zero, so a pre-#1372 entry — which has neither key — reads as ``0``
    while an entry written by a version that recorded only the lines still
    reports them honestly.

    Args:
        name: The source name (the row's first cell).
        entry: The recorded per-source block, of unverified shape.

    Returns:
        The row's cells, in the table's column order.
    """
    cells = entry if isinstance(entry, dict) else {}
    failures = cells.get("failures")
    count = cells.get("failure_count")
    if not isinstance(count, int):
        count = len(failures) if isinstance(failures, list) else 0
    return (
        name,
        str(cells.get("tier", "")),
        str(cells.get("at", "")),
        str(cells.get("ingested", "")),
        str(count),
    )


def _print_status_failures(sources: dict[str, object]) -> None:
    """Print the failure lines the last tick recorded for each source (#1372).

    The count in the table says only that something is wrong; these lines
    name the file the operator now has to go and fetch by hand. Recorded
    text is escaped because it carries remote-supplied file names, and an
    unbalanced Rich tag inside one of them would otherwise abort the very
    command being used to diagnose the failure.

    Args:
        sources: The ``sources`` block, source name -> recorded entry.
    """
    for name, entry in sorted(sources.items()):
        cells = entry if isinstance(entry, dict) else {}
        failures = cells.get("failures")
        if not isinstance(failures, list):
            continue
        for line in failures:
            console.print(f"[yellow]  {name}: {escape(str(line))}[/yellow]")


def _print_status_skipped_steps(skipped: object) -> None:
    """Print the global steps the last tick skipped under contention (#2087).

    Read as defensively as the per-source block: a state file written before
    #2087 has no ``skipped_steps``, and a hand-edited one may hold anything,
    so a non-list value prints nothing rather than killing ``--status``.
    Each line is escaped for the same reason the failure lines are.

    Args:
        skipped: The recorded ``skipped_steps`` value, of unverified shape.
    """
    if not isinstance(skipped, list):
        return
    for line in skipped:
        console.print(f"[yellow]Skipped last tick: {escape(str(line))}[/yellow]")


def _sync_status(vault_path: Path) -> None:
    """Print the per-source last-run + counts from last-run.json (#680)."""
    state_path = _sync_state_path(vault_path)
    if not state_path.exists():
        console.print("[yellow]No sync has run yet (no last-run.json).[/yellow]")
        return
    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        console.print("[red]last-run.json is unreadable.[/red]")
        return
    dry = " (dry-run)" if state.get("dry_run") else ""
    console.print(
        f"[bold]Last sync:[/bold] tier={state.get('tier')}{dry} at {state.get('at')}",
    )
    sources = state.get("sources", {})
    if isinstance(sources, dict) and sources:
        table = Table("source", "last tier", "last run", "ingested", "failed")
        for name, entry in sorted(sources.items()):
            table.add_row(*_status_row(name, entry))
        console.print(table)
        _print_status_failures(sources)
    else:
        console.print("[dim](no per-source runs recorded yet)[/dim]")
    # Outside the branch on purpose: a Tier-B tick touches no source, so its
    # skipped classify or link must not hide behind an empty table.
    _print_status_skipped_steps(state.get("skipped_steps"))


def _sync_tier_a(
    enabled_sources: list[str],
    source: str | None,
) -> None:
    """Echo the Tier-A per-source plan (dry-run skeleton)."""
    sources = [source] if source is not None else enabled_sources
    console.print(
        f"[sync] tier=A (dry-run) enabled sources: "
        f"{', '.join(sources) if sources else '(none)'}",
    )
    for name in sources:
        plan = " -> ".join(resolve_tier_a_plan(name))
        console.print(f"[sync] plan ({name}): {plan}")


def _sync_tier_b() -> None:
    """Echo the Tier-B global plan (dry-run skeleton)."""
    console.print("[sync] tier=B (dry-run) global passes")
    console.print(f"[sync] plan: {' -> '.join(resolve_tier_b_plan())}")


# ---- creek sync: real tier execution (#678) ----------------------------


def _sync_source_input(source: str, config: CreekConfig) -> Path | None:
    """Resolve the local input path for a Tier-A source, or ``None`` (#678)."""
    rel = getattr(config.sources, source, None)
    if not isinstance(rel, str):
        return None
    return config.source_drive / rel


def _drive_not_ready(config: CreekConfig, *, someone_is_there: bool) -> str | None:
    """Say why Drive can't be synced now, or ``None`` when it can (#2443).

    Google's own client answers a missing sign-in by opening a browser and
    waiting, which hangs a scheduled run. So only a person at a terminal, who
    has the credentials file, is let through to it.

    Args:
        config: The vault's settings, which name the credentials and token.
        someone_is_there: Whether a person ran this at a terminal.

    Returns:
        One line that ends with what to do about it.
    """
    from creek.ingest.drive_intake import drive_is_connected
    from creek.ingest.gdrive import inspect_token

    drive = config.google_drive
    if drive_is_connected(inspect_token(Path(drive.token_file))):
        return _pictures_not_readable(config)
    if not Path(drive.credentials_file).is_file():
        return (
            f"skipped: Google Drive isn't connected ({drive.credentials_file} not "
            "found). Set it up as docs/ingestion.md says, or set "
            "sync.sources.gdrive to false"
        )
    if someone_is_there:
        return _pictures_not_readable(config)
    return (
        "skipped: Google Drive isn't signed in. Run `creek sync --source gdrive` "
        "in a terminal once"
    )


def _pictures_not_readable(config: CreekConfig) -> str | None:
    """Say why the ``ocr`` settings can't be used, or ``None`` when they can.

    Asked before anything is fetched: a file fetched and not filed is passed
    over as unchanged next time.

    Args:
        config: The vault's settings.

    Returns:
        One line, for ``last-run.json``.
    """
    from creek.ingest.images import ImageIngestor, OcrConfigError

    if config.ocr.enabled:
        try:
            ImageIngestor.from_ocr_config(config.ocr)
        except OcrConfigError as exc:
            return f"skipped: OCR configuration: {exc}"
    return None


def _require_vault(vault_path: Path) -> None:
    """Stop before a lock's folder is made at a mistyped ``--vault``.

    Args:
        vault_path: Where the vault should be.

    Raises:
        typer.Exit: With code ``1`` when there is none.
    """
    from creek.vault.writer import require_vault_layout

    try:
        require_vault_layout(vault_path)
    except FileNotFoundError as exc:
        console.print(f"[red]Vault unavailable: {exc}[/red]")
        raise typer.Exit(code=1) from exc


def _sync_drive(config: CreekConfig, vault_path: Path) -> SourceRunRecord:
    """Fetch what changed in Google Drive and make notes of it (Tier A, #2445).

    Nothing here ends the tick. A Drive that isn't connected, can't be read or
    is being synced already is one line in ``last-run.json`` (#1372), and the
    other sources still run.

    Args:
        config: The vault's settings.
        vault_path: Vault root.

    Returns:
        The notes written, and a line for each thing that wasn't.

    Raises:
        typer.Exit: With code ``1`` when there is no vault at *vault_path*.
    """
    from creek.ingest.drive_intake import (
        DriveReadError,
        DriveSyncBusyError,
        sync_drive,
    )
    from creek.ingest.gdrive import GoogleApiDriveClient

    _require_vault(vault_path)
    client = GoogleApiDriveClient(config.google_drive)
    if not client.is_available():
        return _source_stopped("gdrive", "pull: Google Drive libraries unavailable")
    blocked = _drive_not_ready(config, someone_is_there=_is_interactive())
    if blocked is not None:
        return _source_stopped("gdrive", blocked)
    try:
        intake = sync_drive(client=client, config=config, vault_path=vault_path)
    except DriveReadError as exc:
        return _source_stopped("gdrive", f"pull: {exc}")
    except DriveSyncBusyError:
        return _source_stopped("gdrive", "skipped: another Drive sync is running")
    except ContentMutationBusyError:
        return _source_stopped("gdrive", f"skipped: {CONTENT_MUTATION_BUSY_REASON}")
    unread = [f"no reader for {path.name}" for path in intake.unsupported]
    for line in intake.download.failure_lines:
        # Escaped: the line leads with a remote-supplied file name, and an
        # unbalanced Rich tag inside one would abort the whole tick.
        console.print(f"[yellow][sync] gdrive: pull failed — {escape(line)}[/yellow]")
    written = intake.created + intake.updated
    logger.info("sync.tier_a.ingest source=gdrive ingested=%d", written)
    return SourceRunRecord(
        ingested=written,
        failures=(
            *(f"pull: {line}" for line in intake.download.failure_lines),
            *_render_source_errors("gdrive", [*unread, *intake.errors]),
        ),
    )


def _source_stopped(source: str, reason: str) -> SourceRunRecord:
    """Print and record that a source gave nothing this tick.

    Args:
        source: The configured source name.
        reason: What stopped it, as ``last-run.json`` will say.

    Returns:
        The record.
    """
    # Escaped whole: a file name in it can hold a Rich tag, and Rich reads an
    # unescaped ``[sync]`` as one.
    console.print(f"[yellow]{escape(f'[sync] {source}: {reason}')}[/yellow]")
    logger.info("sync.tier_a.skip source=%s", source)
    return SourceRunRecord(failures=(reason,))


def _render_source_errors(source: str, errors: Sequence[str]) -> tuple[str, ...]:
    """Print one source's ingest errors the way ``creek ingest`` does (#1372).

    Same shape as the block at the end of :func:`ingest` — a count line, then
    one dim line per error — but source-prefixed. The source name has to
    travel with the errors because the strings are already prefixed with the
    *ingestor* type (``[markdown]``), which is not the name the operator
    toggled on in ``sync.sources`` and not what they see in the argv.

    Args:
        source: The configured source name this ingest ran for.
        errors: The ingestor's per-input error strings.

    Returns:
        The same errors, prefixed for :class:`SourceRunRecord` — empty when
        there were none.
    """
    if not errors:
        return ()
    console.print(f"[yellow][sync] {source}: {len(errors)} ingest error(s)[/yellow]")
    for err in errors:
        console.print(f"  [dim]{escape(err)}[/dim]")
    return tuple(f"ingest: {err}" for err in errors)


def _sync_ingest_source(
    source: str, config: CreekConfig, vault_path: Path
) -> SourceRunRecord:
    """Incrementally ingest one Tier-A source; report what it did (#678/#1372).

    Returns an empty record when the source has no ingestor, and a record
    carrying a failure line when its path is missing — a renamed folder or an
    unmounted source drive is the most common way a schedule silently stops
    ingesting, so it belongs in the durable record and not only in a log nobody
    reads.
    """
    from creek.ingest import INGESTOR_REGISTRY
    from creek.pipeline import sync_ingest_type

    ingest_type = sync_ingest_type(source)
    ingestor_cls = INGESTOR_REGISTRY.get(ingest_type)
    if ingestor_cls is None:
        return SourceRunRecord()
    input_path = _sync_source_input(source, config)
    if input_path is None or not input_path.exists():
        console.print(
            f"[yellow][sync] skipping {source}: source path not found "
            f"({input_path}).[/yellow]",
        )
        logger.info("sync.tier_a.skip source=%s reason=path-missing", source)
        return SourceRunRecord(
            failures=(f"skipped: source path not found ({input_path})",),
        )
    try:
        written, errors, discovered = _run_ingest(
            ingestor_cls=ingestor_cls,
            source_type=ingest_type,
            input_path=input_path,
            vault_path=vault_path,
            reclassify_threshold=config.classification.reclassify_on_edit_threshold,
            incremental=True,
            ocr=config.ocr,
        )
    except ContentMutationBusyError:
        # Recorded, never raised (#2079): an exit here would skip
        # `_write_sync_state` exactly as the comment below describes. Nothing
        # was ingested, and the next tick's incremental pass picks it up.
        console.print(
            f"[yellow][sync] skipping {source}: {CONTENT_MUTATION_BUSY_REASON}"
            "[/yellow]",
        )
        logger.info("sync.tier_a.skip source=%s reason=content-busy", source)
        return SourceRunRecord(failures=(f"skipped: {CONTENT_MUTATION_BUSY_REASON}",))
    recorded = _render_source_errors(source, errors)
    # There is no `creek sync --strict`, and there must not be one here by
    # accident: `strict=True` raises `typer.Exit(1)`, which propagates out of
    # `_sync_run_tier_a` and straight past the `_write_sync_state` call in
    # `sync` — exactly the way the LLM-provider abort does. One unrecognized
    # export would then both fail the launchd unit and destroy the record
    # that the tick ran at all, which is the harm this issue exists to fix.
    _warn_if_discovered_but_empty(
        written=written,
        discovered=discovered,
        source_type=ingest_type,
        label=f"{source} ({ingest_type})",
        strict=False,
        source_path=input_path,
    )
    logger.info("sync.tier_a.ingest source=%s ingested=%d", source, written)
    return SourceRunRecord(ingested=written, failures=recorded)


_CLASSIFY_STEP: Final = "classify"
"""How ``last-run.json`` and the console name a sync tick's classify pass."""

_LINK_STEP: Final = "link"
"""How ``last-run.json`` and the console name a Tier-B link pass."""


def _skip_when_content_busy(step: str, run: Callable[[], object]) -> str | None:
    """Run a global sync step, recording contention instead of raising (#2087).

    ``run_classify`` and ``run_link`` take the content-mutation lock before
    their first batch (and let it go between batches, #2202). When another
    writer keeps it past the bounded wait at that first acquisition, the step
    did not start; raising would skip ``_write_sync_state`` and lose the
    per-source records the tick already made, which is exactly what a
    scheduler log could not recover. Only
    :class:`~creek.vault.mutations.ContentMutationBusyError` is caught: a lock
    timeout raised *under* the hold may follow writes, and propagates.

    Args:
        step: The step's name, :data:`_CLASSIFY_STEP` or :data:`_LINK_STEP`.
        run: The step itself.

    Returns:
        ``None`` when the step ran, else the line ``last-run.json`` records
        under ``skipped_steps``.
    """
    try:
        run()
    except ContentMutationBusyError:
        skipped = f"{step} skipped: {CONTENT_MUTATION_BUSY_REASON}"
        # Escaped: unescaped, Rich reads ``[sync]`` as a markup tag and drops
        # it, which is how every other ``[sync]`` prefix in this module reads.
        console.print(f"[yellow]{escape(f'[sync] {skipped}')}[/yellow]")
        logger.info("sync.%s.skip reason=content-busy", step)
        return skipped
    return None


def _sync_classify(vault_path: Path, config: CreekConfig) -> str | None:
    """Run Tier B's model classify pass (#678); report a busy skip (#2087).

    Returns:
        ``None`` when the pass ran, else its ``skipped_steps`` line.
    """
    from creek.classify.classify_engine import run_classify

    return _skip_when_content_busy(
        _CLASSIFY_STEP,
        lambda: run_classify(
            vault_path=vault_path, config=config, method="llm", force=False
        ),
    )


def _sync_link(vault_path: Path, config: CreekConfig) -> str | None:
    """Run the embeddings linker — Tier B only (R6, #678; busy skip #2087).

    Returns:
        ``None`` when the pass ran, else its ``skipped_steps`` line.
    """
    from creek.link.link_engine import run_link

    return _skip_when_content_busy(
        _LINK_STEP,
        lambda: run_link(
            vault_path=vault_path, config=config, method="embeddings", rebuild=False
        ),
    )


def _sync_index(vault_path: Path) -> None:
    """Regenerate index notes — Tier B only (R6, #678)."""
    from creek.generate.indexes import IndexGenerator

    IndexGenerator(vault_path=vault_path).generate_all()


def _sync_run_tier_a(
    config: CreekConfig,
    vault_path: Path,
    sources: list[str],
) -> SyncTickOutcome:
    """Execute Tier A; return what each source and the tick did (#678/#2087).

    Per source: pull + incremental ingest. Classification is a model's, so it
    runs in Tier B only; the keyword pass Tier A used to run was deleted in
    #2157. Linking and indexing are **never** invoked here either (R6: they
    are O(n²)/global and belong to Tier B).

    What Drive failed to fetch and what couldn't be filed are one record: they
    happened to the same source in the same tick, and the operator reads
    ``last-run.json`` by source, not by step.
    """
    records = {source: _sync_source(source, config, vault_path) for source in sources}
    logger.info("sync.tier_a.done count=%d", len(sources))
    return SyncTickOutcome(records=records, skipped_steps=())


def _sync_source(source: str, config: CreekConfig, vault_path: Path) -> SourceRunRecord:
    """Pull and ingest one source, and let nothing it does stop the others (#2451).

    A tick runs unattended. A lock held too long, a disk that filled or a vault
    on a drive that was unplugged ended it in a traceback, with no record that
    it had run and the later sources never tried.

    Args:
        source: The configured source name.
        config: The vault's settings.
        vault_path: Vault root.

    Returns:
        What the source gave, or the reason it gave nothing.
    """
    try:
        record = (
            _sync_drive(config, vault_path)
            if source == "gdrive"
            else _sync_ingest_source(source, config, vault_path)
        )
    except (OSError, ValueError) as exc:
        logger.exception("sync.tier_a.failed source=%s", source)
        return _source_stopped(source, f"stopped: {type(exc).__name__}: {exc}")
    return record


def _sync_run_tier_b(config: CreekConfig, vault_path: Path) -> SyncTickOutcome:
    """Execute Tier B globally: llm classify -> link -> index (#678).

    Contention is recorded, never raised (#2087). A busy classify ends the
    tick there: link waits on the same lock and would very likely spend a
    second bounded wait on the same holder, and the next tick re-derives both.
    A busy link is recorded and the index still rebuilds, since index
    generation takes no content lock and reflects whatever is on disk.

    Returns:
        The steps contention skipped; Tier B records no per-source entries.
    """
    classify_skip = _sync_classify(vault_path, config)
    if classify_skip is not None:
        logger.info("sync.tier_b.done skipped=classify")
        return SyncTickOutcome(skipped_steps=(classify_skip,))
    link_skip = _sync_link(vault_path, config)
    _sync_index(vault_path)
    logger.info("sync.tier_b.done")
    return SyncTickOutcome(skipped_steps=() if link_skip is None else (link_skip,))


def _sync_dispatch(
    tier_norm: str,
    *,
    dry_run: bool,
    config: CreekConfig,
    vault_path: Path,
    source: str | None,
) -> SyncTickOutcome:
    """Echo (dry-run) or execute the chosen sync tier; return what it did.

    Returns what each source did on a real Tier-A run and which global steps
    contention skipped (for the status file); a dry run returns an empty
    outcome.
    """
    if tier_norm == "A":
        if dry_run:
            _sync_tier_a(config.sync.enabled_sources(), source)
            return SyncTickOutcome()
        # An explicit --source overrides the enable toggle (the operator
        # asked for it by name); otherwise run the enabled set.
        sources = [source] if source is not None else config.sync.enabled_sources()
        return _sync_run_tier_a(config, vault_path, sources)
    if dry_run:
        _sync_tier_b()
        return SyncTickOutcome()
    return _sync_run_tier_b(config, vault_path)


def _install_launchd(
    vault_path: Path,
    minutes: int,
    hour: int,
    out_dir: Path | None,
) -> None:
    """Write both launchd plists and print activation instructions."""
    from creek.sync import Launch, render_launchd_plists

    plists = render_launchd_plists(
        vault=vault_path,
        tier_a_minutes=minutes,
        tier_b_hour=hour,
        launch=Launch.here(),
    )
    base = out_dir or (Path.home() / "Library" / "LaunchAgents")
    base.mkdir(parents=True, exist_ok=True)
    tier_a = base / plists.tier_a_filename
    tier_b = base / plists.tier_b_filename
    tier_a.write_text(plists.tier_a, encoding="utf-8")
    tier_b.write_text(plists.tier_b, encoding="utf-8")
    console.print(f"# wrote {tier_a}")
    console.print(f"# wrote {tier_b}")
    console.print(f"# To activate: launchctl load {tier_a} && launchctl load {tier_b}")


def _print_cron_alternative(vault_path: Path, minutes: int, hour: int) -> None:
    """Print the equivalent crontab, or say honestly why there isn't one.

    An irregular Tier-A cadence is a supported configuration, not a failure:
    the systemd units written alongside this are correct. Only the cron *hint*
    is unavailable, so this prints an explanation and the command still exits
    0. No cron line at all is printed in that case — not even the correct
    Tier-B one — because vixie rejects a crontab as a whole, so a half-file
    pasted into ``crontab -e`` would install nothing.

    Args:
        vault_path: The vault the emitted commands target.
        minutes: The configured Tier-A cadence, in minutes.
        hour: The configured Tier-B nightly hour.
    """
    from creek.sync import Launch, UnrepresentableCadenceError, render_crontab

    try:
        cron = render_crontab(
            vault=vault_path,
            tier_a_minutes=minutes,
            tier_b_hour=hour,
            launch=Launch.here(),
        )
    except UnrepresentableCadenceError as exc:
        console.print("# No crontab is printed for this cadence:")
        for line in textwrap.wrap(
            str(exc),
            width=_CRON_NOTICE_WIDTH,
            break_on_hyphens=False,
        ):
            console.print(f"#   {line}")
        console.print("#   The systemd timer above is monotonic instead:")
        console.print("#   it keeps the interval, but ticks missed while the")
        console.print("#   host was off get no catch-up.")
    else:
        console.print("# Or as cron (crontab -e):")
        for line in cron.splitlines():
            # Unwrapped: half a crontab line is not a crontab line.
            console.print(f"#   {line}", soft_wrap=True)


def _install_systemd(
    vault_path: Path,
    minutes: int,
    hour: int,
    out_dir: Path | None,
) -> None:
    """Write systemd service+timer units (and print the cron alternative)."""
    from creek.sync import Launch, render_systemd_units

    units = render_systemd_units(
        vault=vault_path,
        tier_a_minutes=minutes,
        tier_b_hour=hour,
        launch=Launch.here(),
    )
    base = out_dir or (Path.home() / ".config" / "systemd" / "user")
    base.mkdir(parents=True, exist_ok=True)
    for fname, content in (
        (units.tier_a_service_filename, units.tier_a_service),
        (units.tier_a_timer_filename, units.tier_a_timer),
        (units.tier_b_service_filename, units.tier_b_service),
        (units.tier_b_timer_filename, units.tier_b_timer),
    ):
        (base / fname).write_text(content, encoding="utf-8")
        console.print(f"# wrote {base / fname}")
    # daemon-reload first: systemd caches a unit it previously refused to load,
    # so re-installing over a broken timer looks like a no-op without it.
    console.print("# To activate: systemctl --user daemon-reload")
    console.print(
        "#   then: systemctl --user enable --now "
        "creek-sync-tier-a.timer creek-sync-tier-b.timer",
    )
    _print_cron_alternative(vault_path, minutes, hour)


def _install_schedule(host: str, vault: Path | None, out_dir: Path | None) -> None:
    """Emit schedule units for *host* (launchd|systemd), parametrised by config."""
    if host not in {"launchd", "systemd"}:
        console.print("[red]--install-schedule must be launchd or systemd[/red]")
        raise typer.Exit(code=2)
    config = _load_config_for_vault(vault)
    vault_path = (vault or config.vault_path).expanduser().absolute()
    minutes = config.sync.tier_a_interval_minutes
    hour = config.sync.tier_b_hour
    if host == "launchd":
        _install_launchd(vault_path, minutes, hour, out_dir)
    else:
        _install_systemd(vault_path, minutes, hour, out_dir)
    console.print(
        "# Tokens (OAuth) read from this host's keychain/env; "
        "see docs/sync-scheduling.md",
    )


def _sync_validate_source(
    tier_norm: str,
    source: str | None,
    config: CreekConfig,
) -> None:
    """Reject a Tier-B ``--source`` or an unknown source name (exits 2)."""
    if source is None:
        return
    if tier_norm == "B":
        # --source is a Tier-A concept; Tier B always runs the global passes.
        console.print("[red]--source is not supported with --tier B.[/red]")
        raise typer.Exit(code=2)
    if source not in config.sync.sources:
        known = ", ".join(sorted(config.sync.sources))
        console.print(
            f"[red]Unknown --source '{source}'. Known sources: {known}.[/red]",
        )
        raise typer.Exit(code=2)


def _sync_tier_b_fragment_count(vault_path: Path) -> int:
    """Count the fragments a Tier-B pass could bill an LLM call for (#1335).

    An upper bound, not an invoice: the pass skips fragments that are already
    classified (``force=False``), so the announcement says "up to".

    Args:
        vault_path: Vault root whose ``01-Fragments`` tree is measured.

    Returns:
        The number of fragment notes under ``01-Fragments``, or ``0`` when
        that directory does not exist yet.
    """
    root = vault_path / "01-Fragments"
    if not root.exists():
        return 0
    return sum(1 for _ in root.rglob("*.md"))


def _sync_gate_tier_b(
    tier_norm: str,
    vault_path: Path,
    *,
    dry_run: bool,
    assume_yes: bool,
) -> None:
    """Announce Tier B's cost and, at a TTY, confirm it before spending (#1335).

    Only a real Tier-B pass is gated: Tier A is the cheap per-source chain and
    a dry run spends nothing. The announcement is unconditional because a
    scheduler log is the only place a nightly Tier-B pass is otherwise opaque;
    the *confirmation* is TTY-gated because every unit
    :mod:`creek.sync.schedule` installs invokes a bare
    ``creek sync --tier B --vault <path>`` with no ``--yes`` and no stdin, and
    a prompt there would block forever on a question nobody can answer. The
    skipped confirmation is stated out loud rather than left as an invisible
    fork in behaviour.

    All of this command's added branching lives here so ``sync`` itself gains
    none, mirroring the :func:`_gate_consent` pair above.

    Args:
        tier_norm: The normalised tier, ``"A"`` or ``"B"``.
        vault_path: Vault root the pass would classify.
        dry_run: Whether this invocation only echoes the plan.
        assume_yes: Whether ``--yes`` waived the confirmation.

    Raises:
        typer.Exit: With code ``1`` when the operator declines, before any
            step (and before ``last-run.json``) is touched.
    """
    if tier_norm != "B" or dry_run:
        return
    count = _sync_tier_b_fragment_count(vault_path)
    console.print(
        f"[bold][sync] Tier B will classify up to {count} fragments "
        f"(one LLM call each), then link and rebuild the index.[/bold]",
    )
    if not _is_interactive():
        console.print("[sync] non-interactive; proceeding without confirmation.")
        return
    if not _confirm("Continue?", assume_yes=assume_yes):
        console.print("[yellow]Aborted.[/yellow]")
        raise typer.Exit(code=1)


def _sync_dispatch_guarded(
    tier_norm: str,
    *,
    dry_run: bool,
    config: CreekConfig,
    vault_path: Path,
    source: str | None,
) -> SyncTickOutcome:
    """Dispatch the tier, turning a provider refusal into a legible exit (#1335).

    ``creek classify --method llm`` already catches this refusal; the sync path
    did not, so a Tier-B tick with an unreachable provider (or no cloud
    consent) died with an unhandled traceback into a scheduler log. The
    exception carries its own provider-specific remediation, so this prints
    that text rather than restating it, and lets the exit propagate before
    ``last-run.json`` can record a pass that never ran.

    The handler wraps the whole dispatch rather than only the Tier-B branch,
    which is wider than the risk it covers but cannot misfire: Tier A does
    not classify at all (#2157), so only Tier B's model pass can raise it.
    Keeping one handler here rather than two keeps ``sync`` itself free of a
    ``try`` block.

    Args:
        tier_norm: The normalised tier, ``"A"`` or ``"B"``.
        dry_run: Whether to echo the plan instead of executing it.
        config: The resolved vault config.
        vault_path: Vault root to operate on.
        source: Optional single Tier-A source override.

    Content-lock contention is not handled here: the classify and link steps
    already turn it into ``skipped_steps`` lines (#2087), so a busy tick
    still reaches ``last-run.json`` and exits 0.

    Returns:
        What the tick did: per-source records for a real Tier-A run, and the
        global steps contention skipped.

    Raises:
        typer.Exit: With code ``1`` when the configured LLM provider refuses.
    """
    from creek.classify.classify_engine import LLMProviderUnavailableError

    try:
        outcome = _sync_dispatch(
            tier_norm,
            dry_run=dry_run,
            config=config,
            vault_path=vault_path,
            source=source,
        )
    except LLMProviderUnavailableError as exc:
        console.print(f"[red][sync] tier {tier_norm} aborted: {exc}[/red]")
        raise typer.Exit(code=1) from exc
    return outcome


@app.command()
def sync(
    tier: str = typer.Option(
        "A", "--tier", help="A (cheap, per-source) or B (nightly)"
    ),
    source: str | None = typer.Option(
        None,
        "--source",
        help="Limit a Tier-A run to one source (explicitly overrides its toggle)",
    ),
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        help=(
            "Echo the ordered plan and run nothing. Opt-in: a bare invocation "
            "executes the tier, and Tier B spends one LLM call per "
            "unclassified fragment before linking and rebuilding the index."
        ),
    ),
    yes: bool = typer.Option(
        False, "--yes", "-y", help="Skip the interactive Tier-B confirmation."
    ),
    install_schedule: str | None = typer.Option(
        None,
        "--install-schedule",
        help="Emit schedule units for a host (launchd|systemd) and exit",
    ),
    schedule_out_dir: Path | None = typer.Option(
        None,
        "--schedule-out-dir",
        help="Directory to write emitted schedule units (default: host standard)",
    ),
    status: bool = typer.Option(
        False,
        "--status",
        help="Show the per-source last run + counts from last-run.json and exit",
    ),
    vault: Path | None = typer.Option(None, help="Obsidian vault path"),
) -> None:
    """Run a scheduled sync pass, emit schedule units, or show status.

    ``--tier A`` is the cheap per-source pass (pull -> incremental ingest) for
    each enabled source; ``--tier B`` is the nightly global
    pass (LLM classify -> link -> index). Linking and indexing run only in Tier
    B (R6). A bare invocation executes the chosen tier; ``--dry-run`` is the
    opt-in that echoes the ordered plan and runs nothing.

    Tier B spends one LLM call per unclassified fragment, so it announces that
    cost on every run and asks for confirmation **only at an interactive
    terminal**: ``--yes`` skips the question, and a scheduled or otherwise
    non-interactive run (every unit ``--install-schedule`` writes) proceeds
    unprompted. Every run records
    ``00-Creek-Meta/State/sync/last-run.json``; because every step is
    idempotent, a missed tick self-heals on the next run (no catch-up queue).
    A classify or link pass that meets content-lock contention is recorded
    there under ``skipped_steps`` and the tick still exits 0 (#2087).

    ``--install-schedule launchd|systemd`` emits the host's schedule units and
    exits; ``--status`` prints the per-source last-run table and exits.
    """
    if status:
        # Status only needs the vault path; avoid loading (and possibly failing
        # on) the config when --vault is explicitly given.
        _sync_status(vault or _load_config_for_vault(None).vault_path)
        return

    if install_schedule is not None:
        _install_schedule(install_schedule, vault, schedule_out_dir)
        return

    tier_norm = tier.upper()
    if tier_norm not in {"A", "B"}:
        console.print("[red]--tier must be A or B[/red]")
        raise typer.Exit(code=2)

    config = _load_config_for_vault(vault)
    vault_path = vault or config.vault_path
    _sync_validate_source(tier_norm, source, config)
    # After validation on purpose: announcing a cost for an invocation that is
    # about to be rejected as a usage error would be misleading.
    _sync_gate_tier_b(tier_norm, vault_path, dry_run=dry_run, assume_yes=yes)

    outcome = _sync_dispatch_guarded(
        tier_norm,
        dry_run=dry_run,
        config=config,
        vault_path=vault_path,
        source=source,
    )

    prior = _write_sync_state(
        vault_path,
        tier_norm,
        dry_run=dry_run,
        source_records=outcome.records,
        skipped_steps=outcome.skipped_steps,
    )
    if prior is not None:
        console.print(
            f"[sync] (previous run: tier={prior.get('tier')} at {prior.get('at')})",
        )
    mode = "planned" if dry_run else "ran"
    console.print(f"[sync] {mode} tier={tier_norm}; wrote last-run.json")


def _parse_discord_mode(mode: str) -> DiscordMode:
    """Parse a ``--mode`` string into a :class:`DiscordMode`, or exit 2 (#685)."""
    from creek.ingest.discord_dispatch import DiscordMode

    try:
        return DiscordMode(mode)
    except ValueError:
        valid = ", ".join(m.value for m in DiscordMode)
        console.print(f"[red]Unknown --mode '{mode}'. Valid: {valid}.[/red]")
        raise typer.Exit(code=2) from None


def _run_discord_exporter(
    config: CreekConfig,
    vault_path: Path,
    binary: str,
) -> None:
    """Run the real opt-in DM exporter connector (#686)."""
    import subprocess

    from creek.ingest.discord_dispatch import (
        ExporterConnector,
        SubprocessExporterRunner,
        TokenMissingError,
    )

    runner = SubprocessExporterRunner(
        binary, timeout_seconds=config.discord.exporter_timeout_seconds
    )
    try:
        # ``write_fragments`` holds the content lock around the ingest only,
        # never the export; busy is one line and exit 1, with the cursor
        # left where it was (#2086).
        with _exit_1_when_content_busy():
            ExporterConnector(config.discord, runner, vault_path).run()
    except TokenMissingError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=1) from exc
    except subprocess.CalledProcessError as exc:
        console.print(f"[red]Discord exporter failed: {exc}[/red]")
        raise typer.Exit(code=1) from exc
    console.print("[green][discord] exporter run complete; staged + ingested.[/green]")


def _run_discord_data_package(vault_path: Path, package: Path) -> None:
    """Ingest a downloaded Discord Data Package incrementally (#688).

    The clean, always-available compliant path — no token, no ToS concern. Stable
    Discord ids make a re-pointed package a clean no-op (only new messages cost).
    """
    from creek.ingest.discord import run_discord_data_package

    if not package.exists():
        console.print(f"[red]Data Package path does not exist: {package}[/red]")
        raise typer.Exit(code=1)
    if not package.is_dir():
        console.print(
            f"[red]Data Package must be the unzipped export directory, "
            f"not a file: {package}[/red]"
        )
        raise typer.Exit(code=1)
    # ``write_fragments`` holds the content lock around its writes (#2086).
    with _exit_1_when_content_busy():
        new_count = run_discord_data_package(vault_path, package)
    console.print(
        f"[green][discord] data_package ingested {new_count} new fragment(s).[/green]"
    )


def _run_real_discord_mode(
    selected: DiscordMode,
    config: CreekConfig,
    vault_path: Path,
    *,
    dry_run: bool,
    package: Path | None,
) -> bool:
    """Run the exporter / Data Package helper if its gate is met (#686/#688).

    Returns ``True`` when a real ingest ran (the caller should stop), ``False``
    when no real path applies and the caller should fall back to the echo plan.
    """
    from creek.ingest.discord_dispatch import DiscordMode

    if dry_run:
        return False
    discord = config.discord
    binary = discord.exporter_binary
    if selected is DiscordMode.EXPORTER and discord.exporter.enabled and binary:
        _run_discord_exporter(config, vault_path, binary)
        return True
    if (
        selected is DiscordMode.DATA_PACKAGE
        and discord.data_package.enabled
        and package is not None
    ):
        _run_discord_data_package(vault_path, package)
        return True
    return False


def _dispatch_discord(
    selected: DiscordMode,
    config: CreekConfig,
    vault_path: Path,
    *,
    dry_run: bool,
    package: Path | None = None,
) -> None:
    """Run the exporter / Data Package helper, else echo the mode plan (#686/#688)."""
    from creek.ingest.discord_dispatch import ModeDisabledError, resolve_discord_handler

    if _run_real_discord_mode(
        selected, config, vault_path, dry_run=dry_run, package=package
    ):
        return

    try:
        handler = resolve_discord_handler(selected, config.discord)
    except ModeDisabledError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=2) from exc

    handler.announce()
    for line in handler.plan():
        console.print(line)
    if not dry_run:
        console.print(
            "[dim][discord] echo only — pass --package <path> for data_package, "
            "set discord.exporter_binary for the exporter, or run the bot for "
            "bot_capture.[/dim]",
        )


@app.command()
def discord(
    mode: str = typer.Option(
        ..., "--mode", help="data_package | exporter | bot_capture"
    ),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Echo the plan without running"
    ),
    package: Path | None = typer.Option(
        None, "--package", help="Path to a downloaded Discord Data Package to ingest"
    ),
    vault: Path | None = typer.Option(None, help="Obsidian vault path"),
) -> None:
    """Dispatch a Discord ingest mode (#685/#686/#688).

    Resolves ``--mode`` against the configured Discord toggles. When
    ``exporter`` is enabled and ``discord.exporter_binary`` is set (and not
    ``--dry-run``), runs the real opt-in user-token DM exporter. When
    ``data_package`` is selected with ``--package <path>`` (and not
    ``--dry-run``), incrementally ingests the downloaded Data Package. Otherwise
    echoes the mode's plan. The ``exporter`` mode is opt-in (off by default) and
    prints a Terms-of-Service caveat. The Discord token lives in the
    environment, never in config; the Data Package path carries no token.
    """
    selected = _parse_discord_mode(mode)
    config = _load_config_for_vault(vault)
    vault_path = vault or config.vault_path
    _dispatch_discord(selected, config, vault_path, dry_run=dry_run, package=package)


def _run_pipeline_or_exit(
    pipeline: Pipeline, *, source_path: Path, vault_path: Path
) -> PipelineResult:
    """Run *pipeline*, turning every refusal into a message and exit 1.

    Each exception below is a deliberate refusal rather than a crash, so
    each is reported in the operator's own terms instead of as a
    traceback. They are handled here, out of line, so that ``process``
    itself stays under the complexity gate as refusals are added.

    Note the absence of a bare ``except OSError``: it would swallow the
    unrelated filesystem errors ``Pipeline.run`` raises from its yield
    summary and index writes, turning a genuine crash into a polite
    refusal. Only the named types are caught.

    Args:
        pipeline: The configured pipeline to run.
        source_path: Directory of source files to process.
        vault_path: Obsidian vault root to write results into.

    Returns:
        The completed :class:`~creek.pipeline.PipelineResult`.

    Raises:
        typer.Exit: With code ``1`` when the pipeline refuses to run, or when
            it met content-lock contention — at its stage 2-4 hold (#2086),
            where nothing was written, or at its link stage (#2087), where
            stages 2-4 may already have written and a re-run converges.
    """
    try:
        # Stages 2-4 hold the content lock (#2086) and stage 5 links under the
        # engine's own hold (#2087); a busy vault at either is one line and
        # exit 1, not a traceback.
        with _exit_1_when_content_busy():
            return pipeline.run(source_path=source_path, vault_path=vault_path)
    except RedactionRequiredError as exc:
        console.print(f"[red]Redaction gate: {exc}[/red]")
        raise typer.Exit(code=1) from exc
    except (SymlinkEscapedSourceError, EscapingSymlinkError) as exc:
        # ``EscapingSymlinkError`` is reachable only with
        # ``redaction.enabled: false``, which returns early from
        # ``_run_redaction`` before the #1087 check. The ingestor gate is
        # then what stops the run, and its refusal must read like a
        # refusal rather than a traceback (#1294). Both say the same
        # thing to the operator, so they share one arm.
        console.print(f"[red]Symlink containment: {exc}[/red]")
        raise typer.Exit(code=1) from exc
    except EmbeddingModelUnavailableError as exc:
        # The deleted ``LinkingPipeline`` already loaded the model, so
        # this failure was always *reachable* from ``creek process`` — it
        # was simply never handled, and surfaced as a traceback. #1303
        # gives it the same treatment ``creek link`` has always had: the
        # exception message names the model and spells out the
        # remediation, so print it verbatim and exit non-zero.
        console.print(f"[red]Embedding linker aborted: {exc}[/red]")
        raise typer.Exit(code=1) from exc
    except ConsentLogUnavailableError as exc:
        # The gate before the run passed, so the log was readable then;
        # this is a log that became unreadable mid-run (Stage 0 re-reads
        # it). Name it, rather than letting it surface as a traceback
        # that looks like a crash instead of a refusal (#1312).
        console.print(f"[red]Consent log unavailable: {exc}[/red]")
        raise typer.Exit(code=1) from exc


@app.command()
def process(
    source: Path | None = typer.Option(None, help="Source directory to process"),
    vault: Path | None = typer.Option(None, help="Obsidian vault path"),
    yes: bool = typer.Option(
        False,
        "--yes",
        "-y",
        help="Skip the consent prompt for first-time sources (logged).",
    ),
) -> None:
    """Run the full pipeline: redact, ingest, classify, link, index.

    Aborts with a remediation hint if the redaction scanner finds
    unresolved sensitive matches; run ``creek redact --apply`` first to
    clear them. Per-source consent is enforced — first-time sources
    prompt for confirmation before ingestion. Use ``--yes`` to skip the
    prompt in non-interactive contexts (the bypass is logged).

    Every fragment is classified by the configured model (#2157). With no
    reachable model the run ingests and writes the fragments, tiered and
    unclassified, then stops before linking and exits ``1``: classification
    needs a model. There is no keyword pass and no ``--no-llm``.
    """
    config = _load_config_for_vault(vault)
    source_path = source or config.source_drive
    vault_path = vault or config.vault_path

    console.print(
        f"[bold green]Running full pipeline: "
        f"source={source_path}, vault={vault_path}[/bold green]"
    )

    # Above ``_gate_consent``, never below it — see the helper's docstring
    # for why the consent summary is itself an out-of-root read (#1294).
    _assert_ingest_source_contained(source_path)

    consent_manager = _gate_consent(
        source_path=source_path,
        vault_path=vault_path,
        source_type="pipeline",
        assume_yes=yes,
    )

    pipeline = Pipeline(config=config, consent_manager=consent_manager)

    result = _run_pipeline_or_exit(
        pipeline, source_path=source_path, vault_path=vault_path
    )

    console.print(f"[bold]Files scanned:[/bold] {result.files_scanned}")
    console.print(f"[bold]Fragments created:[/bold] {result.fragments_created}")
    if result.updated:
        console.print(f"[bold]Updated:[/bold] {result.updated}")
    if result.already_filed:
        console.print(f"[bold]Already in your vault:[/bold] {result.already_filed}")
    _print_joined(result)
    console.print(f"[bold]Classifications made:[/bold] {result.classifications_made}")
    _print_link_summaries(result)
    console.print(f"[bold]Indexes generated:[/bold] {result.indexes_generated}")
    console.print(
        f"[bold]Model:[/bold] {result.model_classified} classified | "
        f"[bold]Local-model:[/bold] {result.local_model_processed} embedded/OCR'd | "
        f"[bold]Unclassified:[/bold] {result.unclassified} (no model verdict)"
    )
    _print_source_coverage(result, vault_path)
    for notice in result.notices:
        _print_ingest_warning(notice)
    error_count = len(result.errors)
    error_style = "red" if error_count else "dim"
    console.print(f"[bold {error_style}]Errors:[/bold {error_style}] {error_count}")
    for err in result.errors:
        console.print(f"  [dim]{err}[/dim]")
    _exit_when_classification_unavailable(result)
    _report_model_failures(
        failed=result.model_failures,
        classified=result.model_classified,
        reason=result.model_failure_reason,
    )


def _print_joined(result: ClassifySummary | PipelineResult) -> None:
    """Say how many short chat messages were joined, if any were (ADR-0023).

    Args:
        result: What a sorting run counted.
    """
    from creek.classify.short_chats import joined_line

    if result.notes_joined:
        console.print(joined_line(result.messages_joined, result.notes_joined))


def _report_model_failures(*, failed: int, classified: int, reason: str = "") -> None:
    """Say how many notes the model gave no verdict on, and fail if all of them.

    A model that is reachable and answers nothing used to end as a clean run:
    ``Errors: 0``, exit ``0``, and an unsorted vault (#2405).

    Args:
        failed: Notes the model was asked about and gave no verdict on.
        classified: Notes it did classify.
        reason: Why the last one failed, when the caller knows.

    Raises:
        typer.Exit: With code ``1`` when it classified none of them.
    """
    if not failed:
        return
    because = f" {escape(reason)}." if reason else ""
    console.print(
        f"[red]The model gave no verdict on {failed} of {failed + classified} "
        f"note(s), which stay unclassified.{because} Run [bold]creek classify"
        "[/bold] to try them again.[/red]"
    )
    if not classified:
        raise typer.Exit(code=1)


def _exit_when_classification_unavailable(result: PipelineResult) -> None:
    """Exit ``1`` with the remediation when the run had no model (#2157).

    The fragments are on disk, tiered and unclassified, and linking did not
    run. There is no keyword pass to fall back on: classification needs a
    model, and saying so beats reporting a clean run.

    Args:
        result: The completed pipeline result.

    Raises:
        typer.Exit: With code ``1`` when no model could classify.
    """
    if not result.classification_unavailable:
        return
    console.print(
        "[red]Classification needs a model: no provider configured for the "
        "`classification` stage is reachable, so the fragments were written "
        "unclassified and linking did not run.[/red]",
    )
    console.print(
        "[yellow]Start the local model (Ollama) or configure a provider under "
        "`llm:` in creek_config.yaml, then run [bold]creek classify --method "
        "llm[/bold] and [bold]creek process[/bold] again.[/yellow]",
    )
    raise typer.Exit(code=1)


def _print_source_coverage(result: PipelineResult, vault_path: Path) -> None:
    """Report files the vault holds twice, and files that nobody ingested.

    Silent when there is nothing to say, so a clean run's summary keeps
    its current shape.

    Several ingestors read a text file and the best one's note is kept, so a
    contested file is no news in itself. Before issue #1304 each wrote a note,
    and a vault filled then may still hold the others. A processing run
    doesn't get to delete a note, so this counts them and names the read-only
    check that lists them (#1384), for a vault that has any (#2470).

    *Unclaimed* names files that produced nothing at all, which was
    previously silent.

    Args:
        result: The finished pipeline result.
        vault_path: The vault the run filled.
    """
    from creek.lint.checks.duplicate_source import duplicated_sources

    held_twice = duplicated_sources(vault_path) if result.contested_sources else {}
    if held_twice:
        console.print(
            f"[bold yellow]Files with two notes:[/bold yellow] {len(held_twice)} "
            "(an earlier Creek kept a second one)"
        )
        console.print("  [dim]Nothing is deleted. List them with[/dim]")
        console.print("  [dim]creek lint --check duplicate-source[/dim]")
    if result.unclaimed_sources:
        console.print(
            f"[bold yellow]Unclaimed sources:[/bold yellow] "
            f"{len(result.unclaimed_sources)} "
            "(no ingestor produced a fragment for these)"
        )
        for path in result.unclaimed_sources[:_SOURCE_COVERAGE_SAMPLE]:
            console.print(f"  [dim]{path}[/dim]")


@app.command()
def ingest(
    type: str | None = typer.Option(None, "--type", help="Source type to ingest"),
    input: Path | None = typer.Option(None, "--input", help="Input path"),
    vault: Path | None = typer.Option(None, "--vault", help="Obsidian vault path"),
    yes: bool = typer.Option(
        False,
        "--yes",
        "-y",
        help="Skip the consent prompt for first-time sources (logged).",
    ),
    pin_source_ids: bool = typer.Option(
        False,
        "--pin-source-ids",
        help=(
            "One-time migration: back-fill the ingest ledger with each existing "
            "fragment's existing id, so no id moves under the #1329 "
            "id-derivation fix. Operators MUST run this once after upgrading — "
            "without it the next ingest mints a new id for every markdown "
            "fragment already on disk and leaves the original behind as a "
            "duplicate. Idempotent. --type / --input are ignored."
        ),
    ),
    rewrite_source_paths: bool = typer.Option(
        False,
        "--rewrite-source-paths",
        help=(
            "One-time migration: replace the full path of each fragment's "
            "source file, which names your account and folders, with the key "
            "ingest has recorded since #1575. No id moves. Needs "
            "--pin-source-ids to have run once. Idempotent. --type / --input "
            "are ignored."
        ),
    ),
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        help=(
            "With --pin-source-ids or --rewrite-source-paths: print the plan "
            "and write nothing (no ledger records, no frontmatter changes)."
        ),
    ),
    refresh_dates: bool = typer.Option(
        False,
        "--refresh-dates",
        help=(
            "Backfill: re-extract authored_at on existing fragments "
            "without re-ingesting body content. Idempotent."
        ),
    ),
    refresh_ai_chat: bool = typer.Option(
        False,
        "--refresh-ai-chat",
        help=(
            "Migration: re-split previously-merged Claude/ChatGPT fragments "
            "into per-turn attributed fragments (human=self, AI=ai, "
            "voice_weight 0), removing AI prose from the voice corpus. "
            "Idempotent. --type / --input are ignored."
        ),
    ),
    strict: bool = typer.Option(
        False,
        "--strict",
        help=(
            "Exit non-zero when inputs were discovered but produced 0 "
            "fragments (likely an unrecognized export format)."
        ),
    ),
    since: str | None = typer.Option(
        None,
        "--since",
        help=(
            "Incremental: only process units newer than this ISO timestamp "
            "(e.g. 2026-06-25T00:00:00) or duration (e.g. 7d, 1w)."
        ),
    ),
    incremental: bool = typer.Option(
        False,
        "--incremental",
        help=(
            "Incremental: skip units whose content is unchanged vs the ledger "
            "(ledger-driven; overridden by --since)."
        ),
    ),
    tier: str | None = typer.Option(
        None,
        "--tier",
        help=(
            "Mark every note this import adds as open, personal or intimate. "
            "Without it they are personal. A file whose own front matter is "
            "more private keeps its mark."
        ),
    ),
) -> None:
    """Ingest a specific source type into the vault.

    Resolves ``--type`` against
    :data:`creek.ingest.INGESTOR_REGISTRY`, runs the matching ingestor
    against ``--input``, and writes each produced fragment via
    :class:`~creek.vault.writer.VaultWriter`. Re-running against the same
    input is idempotent: deterministic fragment IDs ensure existing
    files are recognised and skipped.

    ``--pin-source-ids`` is a one-shot migration: it walks ``--vault``
    (or the configured vault) and records each existing fragment's
    **existing** id against its source in the ingest ledger, so the
    #1329 id-derivation fix can never move an id already on disk.
    ``--dry-run`` plans it without writing.

    ``--rewrite-source-paths`` is the one-shot migration after it: it takes
    the host path out of ``source.original_file`` on fragments written before
    #1575, and refuses a vault whose ids were never pinned (#1596).

    ``--refresh-dates`` is a one-shot backfill: it walks
    ``--vault`` (or the configured vault), re-runs the per-format
    authored-date extraction chain against each fragment's source
    file, and rewrites the frontmatter in place. ``--type`` /
    ``--input`` are ignored in refresh mode.
    """
    if _dispatch_ingest_migration(
        vault,
        pin_source_ids=pin_source_ids,
        rewrite_source_paths=rewrite_source_paths,
        dry_run=dry_run,
        refresh_dates=refresh_dates,
        refresh_ai_chat=refresh_ai_chat,
    ):
        return

    if type is None or input is None:
        console.print("[red]--type and --input are required.[/red]")
        raise typer.Exit(code=2)

    declared_tier = _parse_save_tier(tier)
    config = _load_config_for_vault(vault)
    vault_path = vault or config.vault_path
    ingestor_cls = _resolve_ingestor(type)

    if not input.exists():
        console.print(f"[red]Input path not found: {input}[/red]")
        raise typer.Exit(code=2)

    # Above ``_gate_consent``, never below it — see the helper's docstring
    # for why the consent summary is itself an out-of-root read (#1294).
    _assert_ingest_source_contained(input)

    _gate_consent(
        source_path=input,
        vault_path=vault_path,
        source_type=type,
        assume_yes=yes,
    )

    since_dt = _parse_since_arg(since) if since is not None else None

    with _exit_1_when_content_busy():
        written, errors, discovered = _run_ingest(
            ingestor_cls=ingestor_cls,
            source_type=type,
            input_path=input,
            vault_path=vault_path,
            reclassify_threshold=config.classification.reclassify_on_edit_threshold,
            print_summary=True,
            since=since_dt,
            incremental=incremental,
            ocr=config.ocr,
            encodings=config.pinned_encodings(),
            privacy_tier=declared_tier,
        )

    console.print(f"[bold green]Ingested {written} fragment(s).[/bold green]")
    if errors:
        console.print(f"[yellow]Errors: {len(errors)}[/yellow]")
        for err in errors:
            console.print(f"  [dim]{err}[/dim]")

    # Skipped when OCR is switched off, and only then. That warning's whole
    # claim is "files are present and this ingestor reads none of them" —
    # which is false when the ingestor reads .png fine and was told not to
    # look. Printed under the advisory naming `ocr.enabled`, it would send
    # the operator to check file extensions instead of the one key that
    # stopped the run, and under `--strict` it would fail the run for a
    # deliberate configuration choice (#1517).
    from creek.ingest.pipeline import ocr_is_disabled

    if not ocr_is_disabled(ingestor_cls, config.ocr):
        _warn_if_discovered_but_empty(
            written=written,
            discovered=discovered,
            source_type=type,
            strict=strict,
            source_path=input,
        )


def _dispatch_ingest_migration(
    vault: Path | None,
    *,
    pin_source_ids: bool,
    rewrite_source_paths: bool,
    dry_run: bool,
    refresh_dates: bool,
    refresh_ai_chat: bool,
) -> bool:
    """Run whichever one-shot migration ``creek ingest`` was asked for.

    ``--pin-source-ids`` is checked before every other mode, including the two
    refresh migrations: a vault that still needs pinning must not fall through
    into a normal ingest, because that run is precisely the one that derives
    fresh ids and duplicates it (#1329).

    Args:
        vault: ``--vault``, or ``None`` to use the configured vault.
        pin_source_ids: Whether ``--pin-source-ids`` was given.
        rewrite_source_paths: Whether ``--rewrite-source-paths`` was given. It
            follows a pin asked for in the same command, which it depends on.
        dry_run: Whether ``--dry-run`` was given.
        refresh_dates: Whether ``--refresh-dates`` was given.
        refresh_ai_chat: Whether ``--refresh-ai-chat`` was given.

    Returns:
        ``True`` when a migration ran and the caller should return
        immediately; ``False`` to proceed with a normal ingest.

    Raises:
        typer.BadParameter: If ``--dry-run`` is combined with a migration that
            does not support it.
    """
    if pin_source_ids:
        _run_pin_source_ids(vault, dry_run=dry_run)
    if rewrite_source_paths:
        _run_rewrite_source_paths(vault, dry_run=dry_run)
    if pin_source_ids or rewrite_source_paths:
        return True
    if dry_run:
        # Refusing beats ignoring. --dry-run is scoped to the two migrations
        # above; silently running a different one for real while the operator
        # believes they asked for a preview is the worst possible reading of
        # the flag.
        msg = (
            "--dry-run is only supported with --pin-source-ids or "
            "--rewrite-source-paths."
        )
        raise typer.BadParameter(msg)
    if refresh_dates:
        _run_refresh_dates(vault)
        return True
    if refresh_ai_chat:
        _run_refresh_ai_chat(vault)
        return True
    return False


def _print_pin_findings(label: str, lines: list[str]) -> None:
    """Print every finding under *label*, one per line, or nothing if there are none.

    Findings are listed in full rather than counted. Each line names a
    fragment the migration deliberately left unpinned, and an unpinned
    fragment is one the next ingest can still orphan — a bare count would tell
    the operator that a problem exists without telling them which file to fix.
    Each line is markup-escaped because it carries a filesystem path, and a
    path containing ``[`` would otherwise be swallowed as Rich markup or raise
    ``MarkupError`` over the top of the message (#1310).

    ``soft_wrap=True`` is load-bearing for the same reason: Rich's default
    word-wrap breaks a long absolute path across lines mid-token, which is
    exactly the string the operator needs to copy-paste into their next
    command. Letting the terminal wrap it keeps the path intact.

    Args:
        label: Heading for this class of finding, e.g. ``"Conflicts"``.
        lines: Human-readable finding lines from :class:`PinResult`.
    """
    if not lines:
        return
    console.print(f"[yellow]{label}: {len(lines)}[/yellow]")
    for line in lines:
        console.print(f"  [dim]{escape(line)}[/dim]", soft_wrap=True)


def _render_pin_summary(result: PinResult, *, dry_run: bool) -> None:
    """Render the one-screen summary of a ``--pin-source-ids`` run.

    Args:
        result: What the migration did, or would have done under *dry_run*.
        dry_run: Whether this was a plan; when ``True`` nothing was written.
    """
    verb = "Would pin" if dry_run else "Pinned"
    console.print(
        f"[bold green]{verb} {result.pinned} existing fragment id(s) into the "
        "ingest ledger.[/bold green]"
    )
    console.print(f"  already pinned: {result.already_pinned}")
    console.print(f"  examined: {result.examined}")
    if result.repaired:
        # Surfaced rather than folded into "already pinned": a non-zero count
        # is evidence that an earlier run did not finish, which the operator
        # would otherwise have no way to learn.
        console.print(
            f"[yellow]  repaired {result.repaired} half-pinned fragment(s) left "
            "by an interrupted earlier run.[/yellow]"
        )
    # Advisory only, and labelled as such on screen: a fragment that does not
    # re-derive its own id is not a failure — its id was minted by the very
    # build this migration exists to correct. Nothing is gated on this number,
    # so nothing about the run should read as if a low one meant trouble.
    console.print(
        f"  re-derive their own id: {result.reproduced} "
        "(advisory diagnostic only; nothing is gated on it)"
    )
    if dry_run:
        console.print("[yellow]Dry run: nothing was written.[/yellow]")
    _print_pin_findings("Conflicts (pinned none of these)", result.conflicts)
    _print_pin_findings("Unpinnable", result.unpinnable)


def _resolve_existing_vault(vault: Path | None) -> Path:
    """Resolve a vault migration's target and refuse one that does not exist.

    Shared by the ``creek ingest`` vault migrations. It runs before
    :func:`_hold_content_or_exit_1` on purpose (#2086): acquiring the lock
    creates ``00-Creek-Meta/locks/``, so a mistyped ``--vault`` must be
    refused before it can gain one.

    Args:
        vault: ``--vault``, or ``None`` to use the configured vault.

    Returns:
        The resolved, existing vault root.

    Raises:
        typer.Exit: With code ``1`` when the resolved path does not exist.
    """
    config = _load_config_for_vault(vault)
    vault_path = vault or config.vault_path
    if not vault_path.exists():
        console.print(f"[red]Vault path does not exist: {vault_path}[/red]")
        raise typer.Exit(code=1)
    return vault_path


def _run_pin_source_ids(vault: Path | None, *, dry_run: bool) -> None:
    """Execute the #1329 ``--pin-source-ids`` ledger back-fill.

    Resolves the vault path (CLI flag → configured default), invokes
    :func:`creek.ingest.pin_ids.pin_source_ids`, and renders a one-screen
    summary. Exit codes mirror the rest of the CLI: 0 on success (regardless
    of how many fragments were pinned, conflicted or were unpinnable), 1 if
    the vault path is unusable or its content-mutation lock is busy (#2086).

    Args:
        vault: ``--vault``, or ``None`` to use the configured vault.
        dry_run: ``--dry-run``; when ``True`` the plan is printed and neither
            the ledger nor any frontmatter is written.
    """
    from creek.ingest.pin_ids import pin_source_ids

    vault_path = _resolve_existing_vault(vault)
    # Held for --dry-run as well: the plan is read from the same ledger and
    # frontmatter a real run rewrites, and a plan read mid-ingest is wrong.
    with _hold_content_or_exit_1(vault_path):
        result = pin_source_ids(vault_path, dry_run=dry_run)
    _render_pin_summary(result, dry_run=dry_run)


def _run_rewrite_source_paths(vault: Path | None, *, dry_run: bool) -> None:
    """Execute the #1596 ``--rewrite-source-paths`` migration.

    Args:
        vault: ``--vault``, or ``None`` to use the configured vault.
        dry_run: ``--dry-run``; when ``True`` the plan is printed and no
            fragment is written.

    Raises:
        typer.Exit: With code ``1`` when the vault path is unusable, its
            content-mutation lock is busy, or its ids were never pinned.
    """
    from creek.ingest.source_path_rewrite import (
        UnpinnedVaultError,
        rewrite_source_paths,
    )

    vault_path = _resolve_existing_vault(vault)
    with _hold_content_or_exit_1(vault_path):
        try:
            result = rewrite_source_paths(vault_path, dry_run=dry_run)
        except UnpinnedVaultError as exc:
            console.print(
                "[red]No source path was rewritten, because doing it now could "
                f"change your fragments' ids. {escape(str(exc))}[/red]"
            )
            raise typer.Exit(code=1) from exc
    if not result.rewritten and not result.held:
        console.print("[green]No fragment records a full source path.[/green]")
        return
    verb = "Would rewrite" if dry_run else "Rewrote"
    console.print(
        f"[bold green]{verb} the source path of {result.rewritten} "
        "fragment(s).[/bold green]"
    )
    console.print(f"  examined: {result.examined}")
    if dry_run:
        console.print("[yellow]Dry run: nothing was written.[/yellow]")
    _print_pin_findings("Left with their full path", result.held)


def _run_refresh_dates(vault: Path | None) -> None:
    """Execute the FEAT-031 ``--refresh-dates`` backfill.

    Resolves the vault path (CLI flag → configured default), invokes
    :func:`creek.ingest.refresh.refresh_authored_dates`, and renders a
    one-screen summary. Exit codes mirror the rest of the CLI: 0 on
    success (regardless of how many fragments were updated), 1 if the
    vault path is unusable or its content-mutation lock is busy (#2086).
    """
    from creek.ingest.refresh import refresh_authored_dates

    vault_path = _resolve_existing_vault(vault)
    with _hold_content_or_exit_1(vault_path):
        result = refresh_authored_dates(vault_path)
    console.print(
        f"[bold green]Refreshed authored_at on {result.updated} "
        "fragment(s).[/bold green]"
    )
    console.print(f"  scanned: {result.scanned}")
    console.print(f"  already-set: {result.already_set}")
    console.print(f"  no source date: {result.no_date_found}")
    console.print(f"  missing source file: {result.missing_source}")
    console.print(f"  unsupported source: {result.unsupported}")
    if result.errors:
        console.print(f"[yellow]Errors: {len(result.errors)}[/yellow]")
        for err in result.errors:
            console.print(f"  [dim]{err}[/dim]")


def _run_refresh_ai_chat(vault: Path | None) -> None:
    """Execute the ``--refresh-ai-chat`` merged-fragment re-split migration.

    Resolves the vault path (CLI flag → configured default), invokes
    :func:`creek.ingest.refresh.resplit_merged_ai_chat`, and renders a
    one-screen summary. Exit codes: 0 on success, 1 if the vault path is
    unusable or its content-mutation lock is busy (#2086).
    """
    from creek.ingest.refresh import resplit_merged_ai_chat

    vault_path = _resolve_existing_vault(vault)
    with _hold_content_or_exit_1(vault_path):
        result = resplit_merged_ai_chat(vault_path)
    console.print(
        f"[bold green]Re-split {result.resplit} merged AI-chat "
        "fragment(s).[/bold green]",
    )
    console.print(f"  scanned: {result.scanned}")
    console.print(f"  skipped (not merged AI-chat): {result.skipped}")
    if result.errors:
        console.print(f"[yellow]Errors: {len(result.errors)}[/yellow]")
        for err in result.errors:
            console.print(f"  [dim]{err}[/dim]")


def _dispatch_redact(
    *,
    scan: bool,
    apply: bool,
    review: bool,
    source: Path | None,
    vault: Path | None,
    report: bool,
    dry_run: bool,
    verbose: bool,
    assume_yes: bool,
) -> None:
    """Route the ``redact`` command to the selected mode handler.

    The caller (:func:`redact`) guarantees that exactly one of ``scan``,
    ``apply``, or ``review`` is ``True`` before invocation, so the final
    ``review`` branch is reached by elimination. The invariant is
    re-asserted defensively below to keep the coupling explicit.

    Args:
        scan: ``--scan`` flag.
        apply: ``--apply`` flag.
        review: ``--review`` flag.
        source: ``--source`` path (scan/apply).
        vault: ``--vault`` path. Required by ``--review`` as the tree to
            re-scan; optional for ``--scan``/``--apply``, where it locates
            ``creek_config.yaml`` and, for ``--apply``, receives the audit
            record.
        report: ``--report`` flag (scan).
        dry_run: ``--dry-run`` flag (apply).
        verbose: ``--verbose`` flag.
        assume_yes: ``--yes`` flag (apply).
    """
    from creek.redact.cli_commands import (
        require_flag,
        run_apply,
        run_review,
        run_scan,
    )

    if scan:
        src = require_flag(source, "--scan", "--source", console)
        run_scan(src, report=report, verbose=verbose, console=console, vault=vault)
        return
    if apply:
        src = require_flag(source, "--apply", "--source", console)
        run_apply(
            src,
            dry_run=dry_run,
            verbose=verbose,
            assume_yes=assume_yes,
            console=console,
            vault=vault,
        )
        return
    # Invariant: redact() rejects any flag combination where review is
    # not the sole mode flag, so reaching this branch implies review=True.
    if not review:  # pragma: no cover — defence in depth
        msg = "dispatch reached without a mode flag"
        raise RuntimeError(msg)
    vlt = require_flag(vault, "--review", "--vault", console)
    run_review(vlt, verbose=verbose, console=console)


@app.command()
def redact(
    scan: bool = typer.Option(False, "--scan", help="Scan for sensitive content"),
    apply: bool = typer.Option(
        False, "--apply", help="Apply redactions to matched files"
    ),
    review: bool = typer.Option(
        False, "--review", help="Re-scan a vault and render its review queue"
    ),
    source: Path | None = typer.Option(
        None, "--source", help="Source path (scan/apply)"
    ),
    vault: Path | None = typer.Option(
        None,
        "--vault",
        help="Vault path (review; also config/audit root for scan/apply)",
    ),
    report: bool = typer.Option(
        False, "--report", help="Include the detailed markdown report (scan)"
    ),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Scan but do not modify files (apply)"
    ),
    verbose: bool = typer.Option(
        False, "--verbose", "-v", help="Show per-match details"
    ),
    assume_yes: bool = typer.Option(
        False, "--yes", "-y", help="Skip the confirmation prompt (apply)"
    ),
) -> None:
    """Scan for sensitive data, apply redactions, or review a vault.

    Exactly one of ``--scan``, ``--apply``, or ``--review`` must be given.
    """
    if sum([scan, apply, review]) != 1:
        console.print("[red]Specify exactly one of --scan, --apply, --review.[/red]")
        raise typer.Exit(code=2)
    _dispatch_redact(
        scan=scan,
        apply=apply,
        review=review,
        source=source,
        vault=vault,
        report=report,
        dry_run=dry_run,
        verbose=verbose,
        assume_yes=assume_yes,
    )


_CLASSIFY_METHODS = ("llm",)
"""The one classifier ``creek classify --method`` accepts.

``rules``, the keyword classifier, was deleted in #2157 (epic #2155). The
flag stays so a script that names ``--method llm`` keeps working; a script
that names ``rules`` is refused with the reason.
"""

_REATOMIZE_DIRECTIONS: Final[tuple[str, ...]] = get_args(ReatomizeDirection)
"""Directions ``creek classify --reatomize-direction`` accepts.

Derived from the config ``Literal`` rather than retyped beside it, so the
flag and the YAML key cannot drift apart — the same fix #1259 applied to
the link methods and report types in :mod:`creek.surface_modes`. When
``aggregate`` was retired (#1342) the hand-written copy here was the last
place still advertising it.
"""

_RETIRED_REATOMIZE_DIRECTION: Final[str] = "aggregate"
"""The one direction that is refused with an explanation, not just a list.

An operator's shell script may still pass it, and "unknown value" alone
would read as a typo rather than as a deliberate removal.
"""


_CLASSIFY_METHOD_HELP: str = (
    "Classification method: llm, the only one (the keyword 'rules' "
    "classifier was deleted). It calls the provider configured "
    "under llm: in creek_config.yaml; the default 'ollama' provider is "
    "local, while any cloud provider (e.g. 'anthropic') requires its API "
    "key plus CREEK_CLOUD_CONSENT=1 (the legacy CREEK_ANTHROPIC_CONSENT is "
    "still honored) to be set in the environment before the run "
    "(your acknowledgement that fragment text will leave this machine)."
)


def _print_retired_direction_hint(direction: str) -> None:
    """Explain the removal when a rejected direction is the retired one.

    Extracted rather than inlined: ``classify`` is already a long line of
    guards and xenon's ``--max-modules B`` bites on this module's total
    score, so the extra branch lives here.

    Args:
        direction: The rejected ``--reatomize-direction`` value.
    """
    if direction != _RETIRED_REATOMIZE_DIRECTION:
        return
    console.print(
        "[yellow]That value is no longer supported. It never did anything "
        "from this flag, so it has been removed. Use one of the values "
        "above.[/yellow]",
    )


def _preflight_cloud_consent(config: CreekConfig) -> None:
    """Abort early when ``--method llm`` will hit a cloud-consent gate.

    Issue #320: previously the consent requirement only surfaced once the
    cloud provider was instantiated mid-classify run, after vault load and
    first-fragment iteration. This pre-flight inspects the resolved config
    plus the live process environment and surfaces the exact remediation
    BEFORE any fragment work begins.

    Provider-neutral (#606): it fires for *any* cloud provider via
    :func:`~creek.classify.llm.providers.provider_is_cloud` and accepts the
    neutral ``CREEK_CLOUD_CONSENT`` or the legacy ``CREEK_ANTHROPIC_CONSENT``.
    No-ops for local providers (Ollama), and silent when consent is already on
    file (the run continues normally).

    Args:
        config: Loaded :class:`CreekConfig` for the current invocation.

    Raises:
        typer.Exit: With code ``1`` when a cloud provider is selected but
            cloud-egress consent is missing.
    """
    from creek.classify.llm.consent import (
        CLOUD_CONSENT_ENV,
        LEGACY_CONSENT_ENV,
        has_cloud_consent,
    )
    from creek.classify.llm.providers import (
        provider_display_name,
        provider_is_cloud,
    )

    # Per-stage routing (#646): a cloud provider configured for ANY stage
    # (not just the global default) requires consent — check them all, and name
    # the offending stage so the operator looks at the right config key.
    cloud_stage = next(
        (
            (label, cfg.provider.strip().lower())
            for label, cfg in config.llm.iter_stage_configs()
            if provider_is_cloud(cfg.provider.strip().lower())
        ),
        None,
    )
    if cloud_stage is None:
        return
    if has_cloud_consent():
        return
    stage_label, provider = cloud_stage
    name = provider_display_name(provider)
    console.print(
        f"[red]{name} provider configured for the '{stage_label}' LLM stage "
        f"in creek_config.yaml (llm.{stage_label}.provider: {provider}), but "
        "cloud processing requires explicit consent.[/red]",
    )
    console.print(
        f"[yellow]Set [bold]{CLOUD_CONSENT_ENV}=1[/bold] "
        "(also accepts 'true' or 'yes'; the legacy "
        f"[bold]{LEGACY_CONSENT_ENV}[/bold] is still honored) to confirm "
        f"that fragment content may be sent to {name}'s servers, then "
        "re-run [bold]creek classify --method llm[/bold].[/yellow]",
    )
    console.print(
        "[dim]To keep classification fully local instead, set "
        "[bold]llm.provider: ollama[/bold] in your creek_config.yaml.[/dim]",
    )
    raise typer.Exit(code=1)


@app.command()
def classify(
    vault: Path | None = typer.Option(None, help="Obsidian vault path"),
    method: str = typer.Option("llm", help=_CLASSIFY_METHOD_HELP),
    force: bool = typer.Option(
        False,
        "--force",
        help="Overwrite fragments classified as method: manual.",
    ),
    calibrate: bool = typer.Option(
        False,
        "--calibrate",
        help=(
            "Run the LLM classifier against the calibration fixture and "
            "print per-dimension agreement. Skips the vault "
            "run, but still requires a valid creek_config.yaml because "
            "the LLM provider settings come from `llm:` there."
        ),
    ),
    calibration_fixture: Path | None = typer.Option(
        None,
        "--calibration-fixture",
        help=(
            "Path to a calibration fixture YAML. Defaults to the examples "
            "that come with Creek."
        ),
    ),
    enforce_floors: bool = typer.Option(
        False,
        "--enforce-floors",
        help=(
            "Exit non-zero if any per-dimension agreement falls below the "
            "documented floor. Use in CI runs that should fail "
            "loud on a regressed prompt or example set."
        ),
    ),
    reatomize: bool = typer.Option(
        False,
        "--reatomize",
        help=(
            "Enable re-atomization for this run regardless of the YAML "
            "default. A fragment whose writer moves through several phases is "
            "cut where the phase changes, and each part is classified. A "
            "fragment whose verdict names no frequency is split at its headings "
            "and paragraphs instead. Fragments sorted before are left as they "
            "are; add --force to look at those too. Costs one more model call "
            "for a fragment, and one for each part it may turn into, also when "
            "it then stays whole."
        ),
    ),
    reatomize_direction: str = typer.Option(
        "auto",
        "--reatomize-direction",
        help=(
            "Override the direction heuristic. 'auto' routes by "
            "source/level and leaves chat messages whole; 'split' forces "
            "zoom-in and cuts those too."
        ),
    ),
) -> None:
    """Run classification on existing vault fragments.

    Every eligible fragment is sent to the configured model (``--method
    llm``, the default and the only method: the keyword ``rules`` classifier
    was deleted in #2157); a call that fails writes no verdict (#2156). Fragments with
    ``classification.method: manual`` are preserved unless ``--force``
    is supplied.

    ``--calibrate`` flips this into calibration mode: instead of touching
    the vault, the classifier runs against the calibration fixture and
    prints per-dimension agreement. Pair with ``--enforce-floors`` in
    CI to fail the build when a dimension regresses below the
    :data:`creek.classify.calibration.DEFAULT_FLOORS` threshold.

    LLM concurrency is governed by ``llm.max_concurrent`` in the
    config, not a CLI flag.
    """
    if calibrate:
        _run_calibration_cli(
            fixture_path=calibration_fixture,
            enforce_floors=enforce_floors,
            vault=vault,
        )
        return

    if method not in _CLASSIFY_METHODS:
        console.print(
            f"[red]Unknown method {method!r}. "
            f"Supported: {', '.join(_CLASSIFY_METHODS)}. Classification is "
            "the model's or nothing: the keyword 'rules' classifier was "
            "deleted.[/red]",
        )
        raise typer.Exit(code=2)
    if reatomize_direction not in _REATOMIZE_DIRECTIONS:
        console.print(
            f"[red]Unknown --reatomize-direction {reatomize_direction!r}. "
            f"Supported: {', '.join(_REATOMIZE_DIRECTIONS)}.[/red]",
        )
        _print_retired_direction_hint(reatomize_direction)
        raise typer.Exit(code=2)

    config = _load_config_for_vault(vault)
    # Issue #320 / #606: surface the cloud-egress consent gate before any
    # vault iteration. The provider's own __init__ also raises, but only
    # after the engine has already started — by then the operator has waited
    # through vault load and per-fragment setup.
    _preflight_cloud_consent(config)
    if reatomize:
        # Late-bind the FEAT-023 CLI overrides into the loaded config so
        # downstream call-sites only ever look at the config object, not
        # at sticky locals. The `reatomize_direction` here is already
        # validated against `_REATOMIZE_DIRECTIONS`, so the cast to the
        # config's `Literal` is sound.
        config.classification = config.classification.model_copy(
            update={
                "reatomize": True,
                "reatomize_direction": cast(
                    "Literal['auto', 'split']",
                    reatomize_direction,
                ),
            },
        )
    vault_path = _resolve_vault(vault)

    from creek.classify.classify_engine import (
        LLMProviderUnavailableError,
        run_classify,
    )

    try:
        with _exit_1_when_content_busy():
            summary = run_classify(
                vault_path=vault_path,
                config=config,
                method=method,
                force=force,
            )
    except LLMProviderUnavailableError as exc:
        # The engine refused to iterate because the configured LLM
        # provider is unreachable. Surface the provider-specific
        # remediation hint and exit non-zero so a shell pipeline does
        # NOT see "Classified N of N" plus a clean exit when zero
        # fragments were actually classified.
        console.print(f"[red]Classification aborted: {exc}.[/red]")
        raise typer.Exit(code=1) from exc

    _print_joined(summary)
    # Issue #321: report manual-preserved and prior-LLM-preserved as
    # distinct counts so the operator can tell genuine hand-curation
    # ("a person tagged these") apart from the OPS-001 resume path
    # ("we left them alone because a previous --method llm run already
    # paid for them"). Collapsing both into "N manual preserved" was a
    # bug: fragments touched only by a failed automated run were
    # incorrectly attributed to a human.
    console.print(
        f"[bold green]Classified {summary.classified} of "
        f"{summary.total} fragment(s) "
        f"({summary.preserved_manual} manual preserved, "
        f"{summary.preserved_llm} previously LLM-classified preserved, "
        # Issue #1356 / #2156: a failed call writes no verdict, so the
        # corpus is under-classified; reported even at zero.
        f"{summary.llm_call_failed} skipped (LLM call failed), "
        # Issue #876: tier assignment is orthogonal to the classification
        # method — preserved fragments get one too — so it is reported as
        # its own count rather than folded into "classified".
        f"{summary.privacy_tiers_assigned} privacy tier(s) assigned, "
        # Issue #877: same reasoning for the praxis axis, which only the
        # model's verdict can raise since #2158.
        f"{summary.praxis_marked} praxis marked, "
        # Issue #2122: the 04-Praxis pages those verdicts produced.
        f"{summary.praxis_written} praxis page(s) written, "
        # Issue #878: and again for hashtag tags. Counts fragments gained,
        # not tags written, so a second run over an unchanged vault reports
        # zero rather than re-reporting the whole vault.
        f"{summary.tags_extracted} tagged, "
        # Issue #1357: also reported at zero. A non-zero value is the only
        # place an operator learns their vault held fragments claiming an
        # LLM classification that never ran — every other count reads them
        # as already done.
        f"{summary.healed_unearned_llm} false LLM-classified mark(s) cleared"
        ").[/bold green]",
    )
    if summary.errors:
        console.print(f"[yellow]Errors: {len(summary.errors)}[/yellow]")
        for err in summary.errors:
            console.print(f"  [dim]{err}[/dim]")
    _report_model_failures(
        failed=summary.llm_call_failed,
        classified=summary.classified,
        reason=summary.llm_failure_reason,
    )


_DEFAULT_CALIBRATION_FIXTURE: Path = (
    Path(__file__).resolve().parent / "classify" / "examples" / "calibration_set.yaml"
)
"""The labelled examples ``creek classify --calibrate`` scores a model on.

Part of the package, so an installed Creek has them too (#2419).
"""


def _run_calibration_cli(
    *,
    fixture_path: Path | None,
    enforce_floors: bool,
    vault: Path | None = None,
) -> None:
    """Drive `creek classify --calibrate` end-to-end (FEAT-017b).

    Loads the fixture, builds an :class:`LLMClassifier` from the
    current config, runs the calibration, and prints the per-dimension
    agreement report. When ``enforce_floors`` is set, exits with code
    1 on a floor breach so a CI invocation surfaces the regression.

    Args:
        fixture_path: Operator-supplied fixture path; ``None`` falls
            back to :data:`_DEFAULT_CALIBRATION_FIXTURE`.
        enforce_floors: Exit non-zero on floor breach when ``True``.
        vault: Optional vault root threaded through for config
            auto-discovery (issue #322).
    """
    from creek.classify.calibration import (
        CalibrationFloorBreachError,
        assert_floors,
        load_fixture,
        run_calibration,
    )
    from creek.classify.llm import LLMClassifier

    resolved = fixture_path or _DEFAULT_CALIBRATION_FIXTURE
    if not resolved.exists():
        console.print(
            f"[red]Calibration fixture not found: {resolved}.[/red] "
            "Pass --calibration-fixture to point at a fixture file."
        )
        raise typer.Exit(code=2)

    config = _load_config_for_vault(vault)
    # `PrivacyTier.OPEN`, stated explicitly because the router requires a tier
    # (#1948): the classifier only ever sees
    # `creek.classify.calibration.load_fixture(...)` output — a labelled fixture
    # (default `creek/classify/examples/calibration_set.yaml`) shipped with
    # Creek, carrying no `privacy_tier` and no vault content. Unlike
    # `creek compile` (#962), there is no fragment here whose tier to thread.
    classifier = LLMClassifier(
        config=config.model_router.resolve("classification", PrivacyTier.OPEN)
    )
    report = run_calibration(classifier, load_fixture(resolved))
    console.print(report.render())

    if enforce_floors:
        try:
            assert_floors(report)
        except CalibrationFloorBreachError as exc:
            console.print(f"[red]{exc}[/red]")
            raise typer.Exit(code=1) from None


@app.command()
def link(
    vault: Path | None = typer.Option(None, help="Obsidian vault path"),
    method: str = typer.Option(
        "embeddings",
        help="Linking method (embeddings|eddies|threads)",
    ),
    rebuild: bool = typer.Option(
        False,
        "--rebuild",
        help="Invalidate the embeddings cache and recompute from scratch.",
    ),
) -> None:
    """Run a single linker stage against the vault.

    Loads every fragment from ``<vault>/01-Fragments/``, runs the chosen
    linker, and writes the resulting links back to fragment frontmatter
    (and any thread/eddy notes). ``--rebuild`` invalidates the cached
    embeddings file before running ``--method embeddings`` so the
    similarity matrix is recomputed from scratch.

    Eddy and thread pages are named by the vault's ``classification`` model
    (#2159); with none reachable they keep a structural placeholder tagged
    ``needs-name`` and the summary says how many.
    """
    if method not in LINK_METHODS:
        console.print(
            f"[red]Unknown method {method!r}. "
            f"Supported: {', '.join(LINK_METHODS)}.[/red]",
        )
        raise typer.Exit(code=2)

    config = _load_config_for_vault(vault)
    vault_path = _resolve_vault(vault)

    from creek.link.cluster_names import cluster_namer_from_config
    from creek.link.link_engine import run_link

    try:
        with _exit_1_when_content_busy():
            summary = run_link(
                vault_path=vault_path,
                config=config,
                method=method,
                rebuild=rebuild,
                namer=cluster_namer_from_config(config),
            )
    except EmbeddingModelUnavailableError as exc:
        # The sentence-transformer model could not be loaded (GAP-008).
        # The exception message already names the model and spells out
        # the remediation, so surface it verbatim and exit non-zero
        # rather than letting the generic handler swallow the guidance.
        console.print(f"[red]Embedding linker aborted: {exc}[/red]")
        raise typer.Exit(code=1) from exc
    console.print(_format_link_summary(summary))


def _print_link_summaries(result: PipelineResult) -> None:
    """Print what ``creek process`` actually persisted at its link stage.

    Replaces the single ``Links found: N`` line, which was the operator-
    facing face of #1303: it summed four in-memory counts — two of which
    (resonance and the since-deleted temporal edges) nothing could persist —
    over a graph the pipeline then discarded. The per-stage phrasing is
    :func:`_format_link_summary`, shared verbatim with ``creek link``, so
    the two entry points describe the same work the same way. The trailing
    total is ``PipelineResult.links_found``, which counts pages written.

    Extracted rather than inlined: ``process`` is already long and
    xenon's ``--max-modules B`` bites on this module's aggregate.

    Args:
        result: The completed pipeline result.
    """
    for summary in result.link_summaries:
        console.print(_format_link_summary(summary))
    console.print(f"[bold]Link pages written:[/bold] {result.links_found}")


def _format_link_summary(summary: LinkSummary) -> str:
    """Render a method-specific summary message for the ``creek link`` CLI.

    Each method gets its own phrasing because the word "link" used to mean
    two incompatible things: pairwise cosine edges cached in the parquet
    (embeddings) and topic clusters that may or may not have been written
    to disk (eddies). Per-method strings name the actual side effect so
    operators can correlate the number with what they see on disk.

    The embeddings sentence carries three separate numbers because they
    are three separate facts and every pairing of them can differ:
    *scanned* is the corpus size, *computed* is the local-model work this
    run paid for (zero on a warm cache), and *cached* is what the parquet
    holds after the write (the whole corpus on that same warm run, or zero
    if the write failed). The similarity edges sit outside all three —
    nothing persists them at all (#1337).

    Args:
        summary: The link summary returned by
            :func:`creek.link.link_engine.run_link`.

    Returns:
        A Rich-markup string ready for :func:`console.print`.

    Raises:
        ValueError: If ``summary.method`` is not a known linker name.
    """
    fragments = summary.fragment_count
    if summary.method == "embeddings":
        # #1303: the previous wording claimed the *edges* were cached in
        # the parquet. Only the vectors are — the similarity edges are
        # computed in memory and dropped, because there is no Resonance
        # writer and Fragment has no ``resonances`` field.
        # #1337: the remaining three claims are now measured rather than
        # assumed. "embedded" conflated the corpus with the vectors this
        # run computed (a warm cache computes none), and the cache clause
        # was a hardcoded assertion that survived an empty vault and a
        # swallowed OSError alike. Only the *pairs* clause says "not
        # written into the vault", so that phrase pins the edge claim.
        body = (
            f"Embeddings linker: {fragments} fragment(s) scanned, "
            f"{summary.fragments_embedded} vector(s) computed"
            f"{_format_due_clause(summary)}, "
            f"{summary.similarity_edges} similar pair(s) found "
            "(not written into the vault); "
            f"{_format_embeddings_cache_clause(summary)}."
        )
    elif summary.method == "eddies":
        body = (
            f"Eddies linker: {fragments} fragment(s) scanned, "
            f"{summary.eddies_detected} eddy(ies) detected, "
            f"{summary.eddies_written} eddy file(s) written to 03-Eddies/, "
            f"{summary.member_fragments_updated} fragment(s) updated with "
            f"`eddies:` wiki-links"
            f"{_format_cluster_stats(summary)}."
        )
    elif summary.method == "threads":
        body = (
            f"Threads linker: {fragments} fragment(s) scanned, "
            f"{summary.threads_detected} thread(s) detected, "
            f"{summary.threads_written} page(s) written to "
            "02-Threads/{Active,Dormant,Resolved}/, "
            f"{summary.member_fragments_updated} fragment(s) updated with "
            "`threads:` wiki-links"
            f"{_format_cluster_stats(summary)}."
        )
    else:
        msg = f"Unknown link method: {summary.method!r}"
        raise ValueError(msg)
    return f"[bold green]{body}[/bold green]"


def _format_due_clause(summary: LinkSummary) -> str:
    """Render how many served vectors still come from titles alone (#2311).

    Empty under the title recipe, which every route uses until #2313, so the
    sentence is unchanged there.

    Args:
        summary: The link summary being rendered.

    Returns:
        ``""``, or a clause counting the due vectors. Counts only.
    """
    if summary.vectors_due == 0:
        return ""
    return (
        f"; {summary.vectors_due} served vector(s) still from titles alone, "
        "due a re-embed"
    )


def _format_embeddings_cache_clause(summary: LinkSummary) -> str:
    """Render the parquet clause for the embeddings sentence.

    Issue #1337: the clause used to be a constant asserting that vectors
    had been cached, which stayed true-looking on the two paths where
    nothing reached disk — a fragmentless vault (the cache write never
    runs) and a swallowed ``OSError`` from a full or read-only volume.
    Both now say so out loud, which is the only operator-visible trace of
    that deliberately-swallowed error.

    Extracted rather than inlined for the same reason as
    :func:`_format_cluster_stats`: xenon's ``--max-modules B`` bites on
    this module's aggregate, so branches live in their own small function.

    Args:
        summary: The link summary being rendered.

    Returns:
        The clause naming the row count the run persisted, or the explicit
        admission that it persisted none.
    """
    # Named from the canonical constants rather than a literal, so a
    # rename of the cache file cannot leave the sentence pointing at a
    # path that no longer exists.
    cache_label = f"{EMBEDDINGS_CACHE_DIR}/{EMBEDDINGS_CACHE_FILENAME}"
    if summary.vectors_persisted > 0:
        return f"{summary.vectors_persisted} vector(s) cached in {cache_label}"
    return f"no vectors written to {cache_label}"


def _format_cluster_stats(summary: LinkSummary) -> str:
    """Render the clustering-health clause for a link summary.

    Issue #880: the largest cluster is the one number that tells an
    operator whether detection degenerated — a single eddy holding 87% of
    the vault used to be invisible from the CLI. Splits and discards are
    reported only when they happened, so an ordinary run stays terse; a
    discard is data loss (those fragments carry no wiki-link at all) and
    therefore always named when non-zero, as is a page no model could name
    (#2159): the name step refused, and the operator should hear it.

    Args:
        summary: The link summary being rendered.

    Returns:
        A clause to append to the method's sentence, starting with ``", "``,
        or an empty string when nothing was detected.
    """
    if summary.largest_cluster_fragments == summary.oversized_discarded == 0:
        return ""
    parts = [f"largest cluster: {summary.largest_cluster_fragments} fragment(s)"]
    if summary.clusters_split:
        parts.append(f"{summary.clusters_split} oversized cluster(s) re-clustered")
    if summary.oversized_discarded:
        parts.append(
            f"{summary.oversized_discarded} fragment(s) discarded as unsplittable",
        )
    if summary.names_pending:
        parts.append(
            f"{summary.names_pending} page(s) left unnamed (no model could name "
            "them; tagged needs-name)",
        )
    return ", " + ", ".join(parts)


@app.command()
def index(
    vault: Path | None = typer.Option(None, help="Obsidian vault path"),
) -> None:
    """Regenerate the Dataview index notes without running the full pipeline.

    Runs only the index stage: rebuilds the per-frequency indexes under
    ``06-Frequencies/``, the master thread index, the eddy map, and the temporal
    and source indexes from whatever fragments and threads already live in the
    vault. Deterministic and local — no ingest, redact, classify, link, or LLM —
    so operators who added fragments or re-linked can refresh the indexes in
    place instead of re-running all of ``process``. Re-running overwrites each
    note with identical content (idempotent).
    """
    from creek.generate.indexes import IndexGenerator

    vault_path = _resolve_vault(vault)
    generated = IndexGenerator(vault_path=vault_path).generate_all()
    rel = ", ".join(str(path.relative_to(vault_path)) for path in generated)
    console.print(
        f"[bold green]Wrote {len(generated)} index note(s): {rel}[/bold green]",
    )


_FILL_SUMMARY_FOLDERS: tuple[str, ...] = (
    "02-Threads",
    "03-Eddies",
    "04-Praxis",
    "05-Wavelength",
    "06-Frequencies",
    "08-Decisions",
    "09-Reference",
    "10-Liminal",
)
"""Vault folders whose markdown population ``creek fill`` reports in its summary."""


def _build_fill_steps(
    vault_path: Path,
    config: CreekConfig,
    *,
    with_compost: bool,
) -> list[tuple[str, Callable[[], object]]]:
    """Build the ordered ``(label, action)`` plan for ``creek fill``.

    Pure orchestration: each action calls an existing step command/function in
    dependency order — embeddings/eddies/thread-page links first (links
    must precede the thread and eddy pages), then the deterministic reports, then
    the index regeneration. ``--with-compost`` appends the deterministic compost
    overview report. No generator logic lives here.

    Args:
        vault_path: Vault root.
        config: Loaded Creek configuration (threaded into the link steps).
        with_compost: When ``True`` append the compost overview report step.

    Returns:
        The ordered list of ``(label, zero-arg callable)`` steps.
    """
    from creek.generate.indexes import IndexGenerator
    from creek.link.cluster_names import cluster_namer_from_config
    from creek.link.link_engine import run_link

    def _link(method: str) -> Callable[[], object]:
        return lambda: run_link(
            vault_path=vault_path,
            config=config,
            method=method,
            rebuild=False,
            namer=cluster_namer_from_config(config),
        )

    # ``creek fill`` has no ``--include-tier`` of its own, and an absent flag
    # means unfiltered on the report surface (#968), so every step states
    # ``ALL`` rather than inheriting a default nobody typed.
    unfiltered = PrivacyTierOverride.ALL
    steps: list[tuple[str, Callable[[], object]]] = [
        ("link/embeddings", _link("embeddings")),
        ("link/eddies", _link("eddies")),
        ("link/threads", _link("threads")),
        ("report/decisions", lambda: _report_decisions(vault_path, unfiltered)),
        ("report/unnamed", lambda: _report_unnamed(vault_path, unfiltered)),
        ("report/paradox", lambda: _report_paradox(vault_path, unfiltered)),
        ("report/synchronicity", lambda: _report_synchronicity(vault_path, unfiltered)),
        ("report/mode-profiles", lambda: _report_mode_profiles(vault_path, unfiltered)),
        # #879: ``fill`` is the "make my vault prod-ready" command, so the voice
        # report belongs in it — otherwise the register samples are only ever
        # written by an operator who knows to run ``report --type voice`` by hand.
        ("report/voice", lambda: _report_voice(vault_path, unfiltered)),
        # #2126: ``/v1`` letters and reflections take the owner's measured
        # style from the persisted fingerprint, so a managed vault needs one.
        ("report/fingerprint", lambda: _report_fingerprint(vault_path, unfiltered)),
        (
            "report/wavelength",
            lambda: _report_wavelength(vault_path, "weekly", unfiltered),
        ),
        ("index", lambda: IndexGenerator(vault_path=vault_path).generate_all()),
    ]
    if with_compost:
        steps.append(("compost/report", lambda: _fill_compost_report(vault_path)))
    return steps


def _fill_compost_report(vault_path: Path) -> object:
    """Run the deterministic compost overview report (the opt-in fill step)."""
    from creek.generate.compost import CompostTracker

    return CompostTracker().generate_compost_report(vault_path)


def _count_markdown(folder: Path) -> int:
    """Count non-hidden markdown files under *folder* (0 when it is absent)."""
    if not folder.exists():
        return 0
    return sum(1 for p in folder.rglob("*.md") if not p.name.startswith("."))


def _format_fill_summary(vault_path: Path) -> str:
    """Render the per-folder population summary line for ``creek fill``."""
    parts = [
        f"{name} {_count_markdown(vault_path / name)}" for name in _FILL_SUMMARY_FOLDERS
    ]
    return "[bold green][fill] done. " + " | ".join(parts) + "[/bold green]"


@dataclass(frozen=True)
class _FillGapCounts:
    """What one walk of the vault found for ``creek fill``'s hints.

    Every gap detector needs the same expensive thing — each fragment's
    frontmatter *and* body, parsed. Bundling their answers lets
    :func:`_scan_fill_gaps` pay for that walk once on a 35k-fragment
    vault instead of once per hint.

    Attributes:
        untiered: Fragments still carrying no privacy tier (#876).
        tags_backfillable: Fragments whose body carries a hashtag the
            frontmatter does not record (#878).
        unearned_llm: Fragments carrying a ``classification_method: llm``
            that the pre-#1358 weighted soft-failure path wrote without any
            LLM having run (#1357). Its own count because these are a *subset*
            of the fragments an operator would call classified, and folding
            them into any other number hides the one population that is
            stranded.
    """

    untiered: int
    tags_backfillable: int
    unearned_llm: int


def _scan_fill_gaps(vault_path: Path) -> _FillGapCounts:
    """Walk the vault once and count every class of fill-time gap.

    The tags detector (#878) deserves a note, because the two obvious
    choices are both wrong. ``tags`` is always written, so it cannot be
    "the key is absent", and "the list is empty" would nag forever
    about the many fragments that genuinely have no hashtags. The
    provable gap is "the free extractor finds a tag the disk does not
    record", which
    :func:`~creek.classify.tags_pass.has_unrecorded_tags` answers in the
    same normalised space the merge works in — comparing raw strings
    would report ``tags: [Recovery]`` beside a body reading ``#recovery``
    as a gap and send the operator off to run a backfill that changes
    nothing. Computing it here rather than in its own function is
    what keeps it free — it rides the walk the others already pay for,
    and must never become a second pass over 35k files.

    The unearned-``llm`` detector (#1357) is the only one
    whose population is *invisible* to every other count: a poisoned
    fragment reads as classified everywhere else. Its proof is the
    three-fact conjunction
    :func:`~creek.classify.provenance_pass.has_unearned_llm_stamp` holds —
    an ``llm`` stamp over a weighted block that is exactly the empty
    default over a flattened legacy classification, which is the artifact
    of a soft-failed weighted call and nothing else.

    The imports are function-local (like the rest of this module's) so a
    bare ``creek --help`` never pays to import the classification stack.

    Args:
        vault_path: Vault root.

    Returns:
        The :class:`_FillGapCounts` for this vault; all zeroes when there
        is no ``01-Fragments`` directory at all.
    """
    from creek.classify.privacy_pass import needs_tier
    from creek.classify.provenance_pass import has_unearned_llm_stamp
    from creek.classify.tags_pass import has_unrecorded_tags
    from creek.vault.reader import iter_vault_fragments

    untiered = 0
    untagged = 0
    unearned_llm = 0
    for _path, fragment, body, raw in iter_vault_fragments(
        vault_path / "01-Fragments",
    ):
        if needs_tier(raw):
            untiered += 1
        if has_unrecorded_tags(fragment.tags, body):
            untagged += 1
        if has_unearned_llm_stamp(fragment, raw):
            unearned_llm += 1
    return _FillGapCounts(
        untiered=untiered,
        tags_backfillable=untagged,
        unearned_llm=unearned_llm,
    )


def _scan_fill_gaps_quietly(vault_path: Path) -> _FillGapCounts | None:
    """Run :func:`_scan_fill_gaps`, swallowing any failure.

    The shared scan is an optimisation, not a step: if it fails, each
    hint below still falls back to its own scan and reports its own
    failure through its own guard, so one broken hint can never silence
    the other.

    Args:
        vault_path: Vault root.

    Returns:
        The counts, or ``None`` when the walk raised.
    """
    try:
        return _scan_fill_gaps(vault_path)
    except Exception as exc:
        logger.warning("fill: shared fragment-gap scan failed: %s", type(exc).__name__)
        return None


def _count_untiered_fragments(
    vault_path: Path,
    scan: _FillGapCounts | None = None,
) -> int:
    """Count fragments under *vault_path* that still carry no privacy tier.

    "Untiered" is both on-disk shapes a fragment that has never been
    through a privacy pass can take: the ``privacy_tier`` key is absent,
    or it is present as ``unclassified`` (issue #876). Since #876 those
    fragments are gated like ``personal`` by every generation flow, so a
    vault full of them silently yields thin drafts and empty mining runs
    — worth telling the operator about.

    Args:
        vault_path: Vault root.
        scan: An already-completed :func:`_scan_fill_gaps` result to read
            the answer out of. Omit it to walk the vault here.

    Returns:
        The number of untiered fragments; ``0`` when the vault has no
        ``01-Fragments`` directory at all.
    """
    if scan is None:
        scan = _scan_fill_gaps(vault_path)
    return scan.untiered


def _count_tags_backfillable_fragments(
    vault_path: Path,
    scan: _FillGapCounts | None = None,
) -> int:
    """Count fragments whose body carries a hashtag ``tags`` does not record.

    See :func:`_scan_fill_gaps` for why "the extractor finds a tag the
    disk is missing", and not "the list is empty", is the gap worth
    reporting (issue #878).

    Args:
        vault_path: Vault root.
        scan: An already-completed :func:`_scan_fill_gaps` result to read
            the answer out of. Omit it to walk the vault here.

    Returns:
        The number of backfillable fragments; ``0`` when the vault has no
        ``01-Fragments`` directory at all.
    """
    if scan is None:
        scan = _scan_fill_gaps(vault_path)
    return scan.tags_backfillable


def _count_unearned_llm_fragments(
    vault_path: Path,
    scan: _FillGapCounts | None = None,
) -> int:
    """Count fragments claiming an LLM classification that never happened.

    The #1357 population: fragments a pre-#1358 weighted run stamped
    ``classification_method: llm`` after the LLM call failed soft. See
    :func:`~creek.classify.provenance_pass.has_unearned_llm_stamp` for the
    on-disk signature and why it cannot match a genuine classification.

    Args:
        vault_path: Vault root.
        scan: An already-completed :func:`_scan_fill_gaps` result to read
            the answer out of. Omit it to walk the vault here.

    Returns:
        The number of mis-stamped fragments; ``0`` when the vault has no
        ``01-Fragments`` directory at all.
    """
    if scan is None:
        scan = _scan_fill_gaps(vault_path)
    return scan.unearned_llm


def _hint_untiered_fragments(
    vault_path: Path,
    scan: _FillGapCounts | None = None,
) -> None:
    """Print the ``creek classify`` nudge when untiered fragments remain.

    Best-effort and advisory, exactly like the other ``creek fill`` hints it
    sits beside: an unreadable fragment must never abort ``creek
    fill`` before a single step has run. Silent on a fully-tiered vault so
    the nag cannot become permanent.

    Args:
        vault_path: Vault root.
        scan: The shared vault walk, when one already succeeded.
    """
    try:
        untiered = _count_untiered_fragments(vault_path, scan)
    except Exception as exc:
        logger.warning("fill: skipping untiered-fragment hint: %s", type(exc).__name__)
        return
    if untiered == 0:
        return
    console.print(
        f"[dim][fill] {untiered} fragment(s) are untiered "
        "(privacy_tier absent or `unclassified`); they are gated like "
        "`personal`, so they contribute summaries only. "
        "Run `creek classify` to assign real tiers.[/dim]",
    )


def _hint_tags_backfill(
    vault_path: Path,
    scan: _FillGapCounts | None = None,
) -> None:
    """Print the backfill nudge when body hashtags are provably unrecorded.

    Own guard, own warning: sharing the untiered hint's ``try`` would let
    one failing scan silently suppress the other hint too. Silent at
    zero, so a vault the operator has already backfilled never nags.

    Reports a **count only** — never a fragment id, a body excerpt, or
    the tags themselves. Any of those would turn an advisory line into an
    unaudited disclosure of vault content through stdout (the
    config-oracle rule, #846 / #848), and the tags are the most
    disclosive of the three.

    The named remedy is a bare ``creek classify`` (#1207), and it is free:
    the resume short-circuit preserves every ``llm``/``manual``-stamped
    fragment — no provider call, no re-classification — while
    :func:`creek.classify.classify_engine._write_tags_only` backfills the
    ``tags`` key and nothing else.

    It deliberately does **not** name ``--method llm --force``, which it used
    to: that works but re-sends the vault to the configured provider to
    recover data already on local disk.

    Args:
        vault_path: Vault root.
        scan: The shared vault walk, when one already succeeded.
    """
    try:
        backfillable = _count_tags_backfillable_fragments(vault_path, scan)
    except Exception as exc:
        logger.warning("fill: skipping tags-backfill hint: %s", type(exc).__name__)
        return
    if backfillable == 0:
        return
    console.print(
        f"[dim][fill] {backfillable} fragment(s) have hashtags in the body "
        "that aren't in their `tags` yet (they came in before Creek "
        "collected tags). Run `creek classify` (no --force) to add them. "
        "It's free for fragments that are already classified: they keep "
        "their classification and gain only the tags.[/dim]",
    )


def _hint_unearned_llm(
    vault_path: Path,
    scan: _FillGapCounts | None = None,
) -> None:
    """Print the nudge for fragments mis-stamped ``llm`` by #1330.

    Its own line and its own guard, like every sibling above: a failing
    count here must not silence the others.

    The population is *invisible* without this line. A poisoned fragment
    reports as classified to every other surface — ``creek classify``
    counts it under ``previously LLM-classified preserved``, the vault
    statistics count it as done — while carrying an ``unclassified``
    verdict that no ordinary run will ever revisit.

    The named remedy is a plain ``creek classify --method llm``, **not**
    ``--force``: since #1357 the engine refuses to honour an unearned
    stamp, so the ordinary run picks up exactly these fragments and leaves
    every already-good one alone rather than re-paying for the vault.

    Reports a **count only**, never a fragment id — the config-oracle rule
    (#846 / #848) that binds every hint on this path.

    Args:
        vault_path: Vault root.
        scan: The shared vault walk, when one already succeeded.
    """
    try:
        mis_stamped = _count_unearned_llm_fragments(vault_path, scan)
    except Exception as exc:
        logger.warning("fill: skipping unearned-llm hint: %s", type(exc).__name__)
        return
    if mis_stamped == 0:
        return
    console.print(
        f"[dim][fill] {mis_stamped} fragment(s) are marked as "
        "LLM-classified, but that call failed, so they look done while "
        "still being unclassified. Run `creek classify --method llm` (no "
        "--force) to classify just those.[/dim]",
    )


def _print_fill_hints(vault_path: Path) -> None:
    """Print ``creek fill``'s advisory hints before the steps run.

    The #876 untiered-fragment hint, the #878 tags-backfill hint and the
    #1357 unearned-``llm`` hint, all from one shared vault
    walk so ``creek fill`` parses every fragment once, not once per hint. The
    ``--upgrade`` offer that used to follow them re-classified keyword
    (``rules``) verdicts; the keyword classifier was deleted in #2157, and a
    model pass over the vault is ``creek classify --method llm``.

    Args:
        vault_path: Vault root.
    """
    gaps = _scan_fill_gaps_quietly(vault_path)
    _hint_untiered_fragments(vault_path, gaps)
    _hint_tags_backfill(vault_path, gaps)
    _hint_unearned_llm(vault_path, gaps)


@app.command()
def fill(
    vault: Path | None = typer.Option(None, help="Obsidian vault path"),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Print the plan without running any step."
    ),
    with_compost: bool = typer.Option(
        False,
        "--with-compost",
        help="Also run the compost overview report (off by default).",
    ),
) -> None:
    """Run the deterministic vault-population sequence in dependency order.

    An umbrella over the existing per-generator steps: it runs the link stages
    (embeddings, eddies, thread-pages), the reports (decisions and paradox are
    judged by a model, #2160; unnamed, synchronicity, mode-profiles, wavelength),
    and
    the index regeneration — so an already-classified, already-embedded vault
    becomes prod-ready from one command. Classification and embedding are
    preconditions, not run here.

    Each step is non-fatal: a failure is logged and the sequence continues, so
    one bad step cannot abort the rest. ``--dry-run`` prints the plan and runs
    nothing. ``--with-compost`` appends the deterministic compost overview
    report, which surveys whatever notes ``creek compost scan`` has filed —
    run that first, or the report has nothing to survey (#882). Every
    underlying step is idempotent, so a second ``creek fill`` is a clean no-op.
    """
    config = _load_config_for_vault(vault)
    vault_path = _resolve_vault(vault)
    steps = _build_fill_steps(vault_path, config, with_compost=with_compost)

    if dry_run:
        console.print("[bold]creek fill plan (dry-run, nothing run):[/bold]")
        for index_, (label, _action) in enumerate(steps, start=1):
            console.print(f"  {index_:>2}. {label}")
        return

    _print_fill_hints(vault_path)

    for label, action in steps:
        console.print(f"[dim][fill] {label} …[/dim]")
        try:
            action()
        except Exception as exc:
            # Orchestrator contract: a single failing step (missing embedding
            # model, empty dimension, I/O error) must not abort the remaining
            # steps. Catch broadly, log, and carry on; the final summary shows
            # what actually populated.
            logger.warning("fill step %s failed: %s", label, type(exc).__name__)
            console.print(f"[yellow][fill] {label} failed: {exc}[/yellow]")

    console.print(_format_fill_summary(vault_path))


@app.command(name="compile")
def compile_(
    fragment_id: str = typer.Argument(..., help="Source fragment ID to roll up"),
    vault: Path | None = typer.Option(None, help="Obsidian vault path"),
    target_kind: str = typer.Option(
        "thread",
        "--target-kind",
        help="Compiled-page surface (thread|eddy|frequency_index)",
    ),
    target_id: str = typer.Option(
        ...,
        "--target-id",
        help="Stable ID of the compiled page (e.g. thread-systems)",
    ),
    target_title: str = typer.Option(
        ...,
        "--target-title",
        help="Human-readable title for the compiled page",
    ),
) -> None:
    """Roll a fragment up into a compiled-layer page.

    Reads the source fragment from ``<vault>/01-Fragments``, calls the
    configured LLM to synthesise claims with per-claim provenance back
    to the fragment ID, and writes the result to the appropriate
    compiled-layer directory. LLM-detected paradoxes are routed to the
    side-channel log under ``00-Creek-Meta/Processing-Log/`` rather
    than flattened into the synthesis page.

    The privacy tier of the fragments being rolled up decides where the
    synthesis runs: an intimate source is forced onto the local model, and
    refused outright when no local model is configured to fall back to.

    A model that runs on this computer reads personal notes in full. Any other
    model gets their titles, and an intimate note is only ever a title.
    """
    from creek.classify.llm.router import IntimateRoutingError
    from creek.compile.engine import TARGET_KINDS, compile_to_vault, default_llm

    if target_kind not in TARGET_KINDS:
        console.print(
            f"[red]Unknown --target-kind {target_kind!r}. "
            f"Supported: {', '.join(TARGET_KINDS)}.[/red]",
        )
        raise typer.Exit(code=2)

    config = _load_config_for_vault(vault)
    vault_path = _resolve_vault(vault)
    kind = cast("CompileTargetKind", target_kind)
    try:
        with _exit_1_when_content_busy():
            written = compile_to_vault(
                fragment_ids=[fragment_id],
                vault_path=vault_path,
                target_kind=kind,
                target_id=target_id,
                target_title=target_title,
                # The content tier alone, with no ceiling term — unlike
                # ``creek_mcp.tools.compile``, which reconciles the two via
                # ``routing_tier``. The CLI operator *is* the vault owner, so
                # there is no caller declaration to reconcile against.
                # Modelling the CLI as ``ceiling=all`` would not be
                # conservative but wrong: ``CEILING_ROUTING_TIER[ALL] ==
                # INTIMATE``, which would pin every compile of every open
                # fragment to the local model.
                llm_factory=lambda tier: default_llm(
                    config.model_router.resolve("generation", tier),
                ),
            )
    except (IntimateRoutingError, ValueError) as exc:
        # Refusals, not crashes: no local model for intimate content, a
        # fragment that is not in the vault, a target outside it, or an LLM
        # answer the engine could not use (#1005). The engine words these for
        # the operator, so the message is the answer and a stack trace would
        # bury it. ``RuntimeError`` is NOT caught whole: ``typer.Exit`` is
        # one, and so is a genuine bug. ``escape`` because a message can
        # quote a fragment id, and ids may carry square brackets.
        console.print(f"[red]{escape(str(exc))}[/red]")
        raise typer.Exit(code=1) from exc
    console.print(
        f"[bold green]Compiled {fragment_id} -> {written}[/bold green]",
    )


def _report_tags(vault_path: Path, override: PrivacyTierOverride) -> None:
    """Generate the tag-garden report.

    Args:
        vault_path: Vault root.
        override: Tier ceiling for the scan (#968). Note the garden is
            fragment-derived only below ``intimate``: the four non-fragment
            scan directories hold note types with no ``privacy_tier``.
    """
    from creek.generate.tags import TagGardenGenerator

    path = TagGardenGenerator(
        vault_path=vault_path,
        override=override,
    ).generate_garden()
    console.print(f"[bold green]Tag Garden generated: {path}[/bold green]")


def _report_unnamed(vault_path: Path, override: PrivacyTierOverride) -> None:
    """Generate the weekly unnamed-fragment digest.

    Args:
        vault_path: Vault root.
        override: The ``--include-tier`` ceiling, threaded into the
            generator (#2241) as MCP ``creek.report`` threads its own.
    """
    from datetime import date as _date
    from datetime import timedelta as _timedelta

    from creek.generate.unnamed import UnnamedDigestGenerator

    config = _load_config_for_vault(vault_path)
    linker = EmbeddingLinker(config=config.embeddings)
    digest_generator = UnnamedDigestGenerator(
        embedding_linker=linker, override=override
    )
    today = _date.today()
    week_start = today - _timedelta(days=today.weekday())
    digest_path = digest_generator.generate_weekly_digest(vault_path, week_start)
    console.print(
        f"[bold green]Unnamed digest generated: {digest_path}[/bold green]",
    )


def _voice_judge(config: CreekConfig) -> VoiceJudge:
    """Return the model that judges the voice reports for this vault (#2161).

    The vault's ``classification`` routes, as cluster naming uses: the
    voice judgment reads the owner's corpus, as classifying does.

    Args:
        config: The vault's own configuration.

    Returns:
        The judge; its routes, possibly none, are resolved on first use.
    """
    from creek.generate.voice_judge import voice_judge_from_config

    return voice_judge_from_config(config)


def _refuse_voice_judgment(
    what: str, refusal: VoiceJudgmentRefusedError, registers: Sequence[str]
) -> NoReturn:
    """Say which voice judgment was refused and exit non-zero (#2161).

    Args:
        what: The report, for the message.
        refusal: The refusal to report.
        registers: The registers left unjudged; empty for the lexicon.

    Raises:
        typer.Exit: Always, with code 1.
    """
    scope = f" for {', '.join(sorted(registers))}" if registers else ""
    remedy = (
        "configure a reachable model for the classification stage"
        if refusal.unavailable
        else "run the report again"
    )
    console.print(
        f"[red]{what} not judged{scope}: {refusal.reason}. "
        f"Nothing was guessed in the model's place; {remedy}.[/red]",
    )
    raise typer.Exit(code=1)


def _refuse_liminal_judgment(
    what: str, refusal: LiminalJudgmentRefusedError
) -> NoReturn:
    """Say a decisions, paradox or synchronicity judgment was refused (#2160).

    Exits non-zero; nothing was written in the model's place.

    Args:
        what: ``"Decision"``, ``"Paradox"`` or ``"Synchronicity"``, for the
            message.
        refusal: The refusal to report.

    Raises:
        typer.Exit: Always, with code 1.
    """
    remedy = (
        "configure a reachable model for the classification stage"
        if refusal.unavailable
        else "run the report again"
    )
    console.print(
        f"[red]No {what.lower()} notes generated: {refusal.reason}. "
        f"Nothing was guessed in the model's place; {remedy}.[/red]",
    )
    raise typer.Exit(code=1)


def _report_voice(vault_path: Path, override: PrivacyTierOverride) -> None:
    """Generate per-register voice profiles and register samples (#879).

    Two halves of one report, over one corpus: the rendered profiles under
    ``07-Voice/`` and the ranked exemplar copies under
    ``07-Voice/Register-Samples/``.

    The second half also **deletes** — a sample whose fragment has left the
    corpus is removed — so this is a report that mutates the vault in both
    directions, and prints both.

    Args:
        vault_path: Vault root.
        override: Tier ceiling for the exemplar walk (#968). Additive to the
            collector's ``allow_intimate`` consent gate, never a replacement
            for it.
    """
    from creek.generate.voice import run_voice_pass

    # Re-resolved from the *resolved* vault_path, deliberately. The command
    # body already loaded a config from the raw ``--vault`` argument, and with
    # ``--vault`` omitted those two can be different files: the command may
    # find its vault via a cwd config while the vault carries its own. For
    # vault-scoped behaviour the vault's file is the intended winner, matching
    # ``_report_unnamed`` above. Bare ``load_config()`` would be wrong twice
    # over — it reads ``creek_config.yaml`` from the *current directory* and
    # never looks inside the vault at all, which is precisely how this knob
    # stayed inert (#1313).
    config = _load_config_for_vault(vault_path, warn_on_missing=False)
    # Both halves, and the prune ordering between them, live in
    # ``run_voice_pass`` so the ``/v1`` voice-profiles job runs exactly this
    # sequence too (#2153).
    summary = run_voice_pass(
        vault_path,
        override=override,
        audience_weighting=config.voice_audience_weighting,
        judge=_voice_judge(config),
    )
    profile_paths = summary.profile_paths
    pruned = summary.samples_removed
    summaries = summary.sample_summaries
    # Announced before the early return, because the emptied corpus that
    # takes that return is exactly the run with the most to delete. This
    # command removes files from the vault, ``creek fill`` runs it
    # unattended, and a silent deletion is one nobody can audit (#879).
    if pruned:
        console.print(
            f"[yellow]Stale register samples pruned ({len(pruned)})[/yellow]",
        )
    if not profile_paths:
        console.print(nothing_written("voice"), style="yellow")
        return
    names = ", ".join(path.stem for path in profile_paths)
    console.print(
        f"[bold green]Voice profiles generated ({len(profile_paths)}): "
        f"{names}[/bold green]",
    )
    registers = ", ".join(sorted(summaries))
    console.print(
        f"[bold green]Register samples written ({len(summaries)}): "
        f"{registers}[/bold green]",
    )
    refusal = summary.refusal
    if refusal is not None:
        # The measurements above were written; the judged halves were not,
        # and saying so is the report's job (#2161).
        _refuse_voice_judgment(
            "Voice samples and patterns", refusal, list(summary.unjudged)
        )


def _report_decisions(vault_path: Path, override: PrivacyTierOverride) -> None:
    """Generate draft Decision notes from decision-signalling fragments (#581).

    Has a model judge which of the vault's fragments record a decision being
    made (#2160) and writes a draft note, with the model's reason, per *new*
    one to ``08-Decisions/Active/``; with no model it says so and exits 1.
    Re-running is idempotent (a fragment already captured by a note is
    skipped). Prints a friendly message
    when there are no new candidates.

    When the unconditional intimate screen refused anything, the withheld
    notice is printed on **stdout** — in *both* branches, and after the
    headline either way. Before #1487 the count reached only a
    ``logger.warning``, so an operator whose one candidate had been refused
    read "no new decision candidates found" on stdout: a false statement
    produced by the tool itself. Printing it in the success branch too is not
    belt-and-braces — a mixed vault writes some notes and refuses others, and
    a green success line with nothing beside it is how a partial report reads
    as a complete one. The single exit path below is what makes "both
    branches" hold by construction rather than by two call sites that can
    drift apart.

    Args:
        vault_path: Vault root.
        override: Tier ceiling for the fragment walk (#968). A written note's
            filename and ``title:`` are a source fragment's title verbatim.
    """
    from creek.generate.decisions import generate_decisions, withheld_notice
    from creek.generate.liminal_judge import (
        LiminalJudgmentRefusedError,
        liminal_judge_from_config,
    )

    config = _load_config_for_vault(vault_path, warn_on_missing=False)
    try:
        report = generate_decisions(
            vault_path,
            override=override,
            judge=liminal_judge_from_config(config),
        )
    except LiminalJudgmentRefusedError as refusal:
        _refuse_liminal_judgment("Decision", refusal)
    if report.notes:
        rels = ", ".join(str(p.relative_to(vault_path)) for p in report.notes)
        console.print(
            f"[bold green]Decision notes generated ({len(report.notes)}): "
            f"{rels}[/bold green]",
        )
    else:
        # The "No decision notes generated" prefix is byte-stable across both
        # tails; only the reason varies, because claiming there were no
        # candidates over a vault this report could not fully read is the
        # falsehood #1487 exists to remove.
        console.print(
            nothing_written("decisions", withheld=report.withheld), style="yellow"
        )
    if report.archived:
        moved = ", ".join(str(p.relative_to(vault_path)) for p in report.archived)
        console.print(
            f"[bold green]Decision notes archived ({len(report.archived)}): "
            f"{moved}[/bold green]",
        )
    notice = withheld_notice(report.withheld)
    if notice is not None:
        console.print(f"[yellow]{notice}[/yellow]")


def _report_lexicon(vault_path: Path, override: PrivacyTierOverride) -> None:
    """Generate the voice lexicon glossary + metaphor index (#580).

    Collects the vault's voice exemplars (sharing the voice report's eligibility
    gate), builds a :class:`~creek.generate.lexicon.Lexicon`, and persists it to
    ``07-Voice/Lexicon/``. Mirrors ``_report_voice``'s friendly "no qualifying
    exemplars" message when the corpus is empty.

    Args:
        vault_path: Vault root.
        override: Tier ceiling for the exemplar walk (#968). Every entry
            records a quoted sentence verbatim.

    The coinages, metaphors and borrowings are a model's (#2161); with none
    reachable, or a refused call, nothing is written and the command exits 1.
    """
    from creek.generate.lexicon import generate_lexicon
    from creek.generate.voice_judge import VoiceJudgmentRefusedError

    config = _load_config_for_vault(vault_path, warn_on_missing=False)
    try:
        lexicon, written_paths = generate_lexicon(
            vault_path, override=override, judge=_voice_judge(config)
        )
    except VoiceJudgmentRefusedError as refusal:
        _refuse_voice_judgment("Lexicon", refusal, ())
    if lexicon is None or not written_paths:
        console.print(nothing_written("lexicon"), style="yellow")
        return
    glossary = written_paths[0]
    console.print(
        f"[bold green]Lexicon generated: {glossary.relative_to(vault_path)} "
        f"({len(lexicon.coined_terms)} coined terms, "
        f"{len(lexicon.metaphors)} metaphors)[/bold green]",
    )


def _report_rhetorical_patterns(
    vault_path: Path,
    override: PrivacyTierOverride,
) -> None:
    """Persist per-register rhetorical-pattern notes (#582).

    Writes the ontology's "### Rhetorical Moves" section per voice register to
    ``07-Voice/Rhetorical-Patterns/``: the moves a model found in each
    register's ranked samples (#2161). With no model, or a refused call, the
    register gets no note and the command says so and exits 1. Mirrors
    ``_report_voice``'s friendly "no qualifying exemplars" message when the
    corpus is empty.

    Args:
        vault_path: Vault root.
        override: Tier ceiling for the exemplar walk (#968). The notes hold
            move names and descriptions, and *which* per-register files exist
            is itself derived from who entered the corpus.
    """
    from creek.generate.voice import VoiceProfileGenerator

    # Vault-scoped, not cwd-scoped — see the comment in ``_report_voice`` (#1313).
    config = _load_config_for_vault(vault_path, warn_on_missing=False)
    unjudged: dict[str, VoiceJudgmentRefusedError] = {}
    written_paths = VoiceProfileGenerator(
        override=override,
        audience_weighting=config.voice_audience_weighting,
        judge=_voice_judge(config),
        on_unjudged=unjudged.__setitem__,
    ).generate_rhetorical_patterns(vault_path)
    if unjudged:
        refusal = min(unjudged.values(), key=lambda found: not found.unavailable)
        _refuse_voice_judgment("Rhetorical patterns", refusal, list(unjudged))
    if not written_paths:
        console.print(nothing_written("rhetorical-patterns"), style="yellow")
        return
    names = ", ".join(str(p.relative_to(vault_path)) for p in written_paths)
    console.print(
        f"[bold green]Rhetorical patterns written ({len(written_paths)}): "
        f"{names}[/bold green]",
    )


def _report_mode_profiles(vault_path: Path, override: PrivacyTierOverride) -> None:
    """Generate per-mode wavelength profiles to 05-Wavelength/Mode-Profiles/ (#583).

    Writes one note per engagement mode that has fragments; prints a friendly
    message when no fragment carries a classified mode.

    Args:
        vault_path: Vault root.
        override: Tier ceiling for the fragment walk (#968). A mode profile
            lists sample fragment titles.
    """
    from creek.generate.wavelength import ModeProfileGenerator

    written_paths = ModeProfileGenerator().generate_mode_profiles(
        vault_path,
        override=override,
    )
    if not written_paths:
        console.print(nothing_written("mode-profiles"), style="yellow")
        return
    names = ", ".join(str(p.relative_to(vault_path)) for p in written_paths)
    console.print(
        f"[bold green]Mode profiles written ({len(written_paths)}): "
        f"{names}[/bold green]",
    )


def _report_wavelength(
    vault_path: Path,
    period: str | None,
    override: PrivacyTierOverride,
) -> None:
    """Generate a descriptive wavelength phase-map to ``05-Wavelength/Phase-Maps/``.

    Wires the deterministic :class:`WavelengthTracker` weekly/monthly generators
    to the report surface. Supports ``--period weekly|monthly`` (today) and
    explicit ``YYYY-Www`` / ``YYYY-MM`` periods. When no fragment carries a
    classified wavelength phase the dimension is unpopulated, so it prints an
    informative message instead of writing a silent empty file. Wavelength
    output is descriptive only — it never prescribes action.

    Period parsing and the write itself live in
    :mod:`creek.generate.wavelength` because ``creek.report`` serves this same
    type over MCP (#1253) and a second parser is exactly the drift that made
    the type unreachable there in the first place.

    Args:
        vault_path: Vault root.
        period: The raw ``--period`` value.
        override: Tier ceiling for the corpus load (#968). ``wavelength`` is
            special-cased out of :data:`_REPORT_DISPATCH` because it needs
            ``--period``, but that is a signature difference, not a licence to
            ignore ``--include-tier``.
    """
    from creek.generate.wavelength import (
        PERIOD_HELP,
        generate_phase_map,
        resolve_period,
    )

    resolved = resolve_period(period)
    if resolved is None:
        console.print(
            f"[red]--period must be {PERIOD_HELP} for wavelength reports.[/red]",
        )
        raise typer.Exit(code=2)
    mode, anchor = resolved

    wavelength_path = generate_phase_map(
        vault_path,
        mode=mode,
        anchor=anchor,
        override=override,
    )
    if wavelength_path is None:
        console.print(nothing_written("wavelength"), style="yellow")
        return

    console.print(
        f"[bold green]Wrote {wavelength_path.relative_to(vault_path)} "
        "(descriptive; non-prescriptive)[/bold green]",
    )


def _report_fingerprint(vault_path: Path, override: PrivacyTierOverride) -> None:
    """Build and persist the voice fingerprint (FEAT-040.2).

    Args:
        vault_path: Vault root.
        override: The ``--include-tier`` ceiling, threaded into the
            generator (#2241) as MCP ``creek.report`` threads its own.
    """
    from creek.generate.ai_style.fingerprint import (
        build_fingerprint,
        save_fingerprint,
    )

    # Was a bare ``load_config()``, which resolves ``creek_config.yaml``
    # against the *current directory* and never reads the vault's own file —
    # so ``--vault X`` silently ignored X's settings and this half of the
    # feature only looked wired. Moving to the vault's config corrects both
    # ``voice_audience_weighting`` and ``ai_style`` in one line (#1313).
    full_config = _load_config_for_vault(vault_path, warn_on_missing=False)
    config = full_config.ai_style
    fingerprint = build_fingerprint(
        vault_path,
        config,
        audience_weighting=full_config.voice_audience_weighting,
        override=override,
    )
    if fingerprint.fragment_count == 0:
        console.print(nothing_written("fingerprint"), style="yellow")
        return
    path = save_fingerprint(fingerprint, vault_path, config)
    thin = (
        " [dim](thin — flagging will be softened)[/dim]"
        if (fingerprint.fragment_count < config.min_fingerprint_fragments)
        else ""
    )
    console.print(
        f"[bold green]Voice fingerprint built from "
        f"{fingerprint.fragment_count} self-authored fragment(s) "
        f"across {len(fingerprint.features)} features → {path}"
        f"[/bold green]{thin}",
    )


def _resolve_voice_fingerprint(
    vault_path: Path,
    ai_style: AIStyleConfig,
    *,
    audience_weighting: VoiceAudienceWeightingConfig,
) -> VoiceFingerprint:
    """Return the vault's voice fingerprint, persisted-first then built.

    Mirrors how ``draft`` consumes the fingerprint: prefer the artefact
    saved at ``<vault>/00-Creek-Meta/voice-fingerprint.json`` and fall back
    to building one from the vault's self-authored fragments when no file
    exists yet.

    Args:
        vault_path: Vault root.
        ai_style: AI-style configuration (fingerprint path + weights).
        audience_weighting: The vault's audience weighting, forwarded to
            ``build_fingerprint`` on the fallback branch. Keyword-only and
            **required, with no default**, because #1410 was precisely a
            default going unnoticed: ``build_fingerprint``'s own parameter
            defaults to ``None``, which means *disabled*, so this one caller
            silently built the fallback fingerprint from the flat platform
            average while every sibling honoured the vault's weighting. A
            default here would let the next caller repeat that.

    Returns:
        A :class:`VoiceFingerprint`; its ``fragment_count`` is ``0`` when
        neither a persisted artefact nor eligible fragments exist — which
        includes the case where *audience_weighting* zeroes the authority of
        every tier the vault holds, since a zero weight drops a fragment from
        the corpus rather than merely down-ranking it.
    """
    from creek.generate.ai_style.fingerprint import (
        build_fingerprint,
        load_fingerprint,
    )

    fingerprint = load_fingerprint(vault_path, ai_style)
    if fingerprint.fragment_count > 0:
        return fingerprint
    return build_fingerprint(
        vault_path,
        ai_style,
        audience_weighting=audience_weighting,
    )


def _print_voice_check_summary(
    *,
    report: ScanReport,
    in_voice: bool,
    max_distance: float,
) -> None:
    """Render the human-readable ``voice-check`` summary.

    Args:
        report: The scan report produced for the target file.
        in_voice: Whether the file scored within bounds.
        max_distance: The threshold the distance was compared against.
    """
    verdict = (
        "[bold green]in voice[/bold green]"
        if in_voice
        else "[bold red]diverges from voice[/bold red]"
    )
    thin = " [dim](thin fingerprint — flagging softened)[/dim]"
    console.print(
        f"voice_distance: {report.voice_distance:.4f} "
        f"(max {max_distance:.4f}) → {verdict}"
        f"{thin if report.thin_fingerprint else ''} "
        "[dim](reported only; never fails a file)[/dim]",
    )
    if report.findings:
        noun = "finding" if len(report.findings) == 1 else "findings"
        console.print(f"[bold]{len(report.findings)} {noun}:[/bold]")
        for finding in report.findings:
            console.print(f"  [dim]L{finding.line}:[/dim] {finding.message}")
    if report.signature_gaps:
        console.print("[bold]Signature moves under-used (not scored):[/bold]")
        for gap in report.signature_gaps:
            console.print(f"  {gap.message}")


def _emit_voice_check_json(
    *,
    target: Path,
    report: ScanReport,
    in_voice: bool,
    max_distance: float,
) -> None:
    """Print a machine-readable JSON object for ``voice-check --json``.

    Args:
        target: The scanned file.
        report: The scan report.
        in_voice: Whether the file scored within bounds.
        max_distance: The threshold compared against.
    """
    payload = {
        "file": str(target),
        "voice_distance": report.voice_distance,
        "max_distance": max_distance,
        "in_voice": in_voice,
        "thin_fingerprint": report.thin_fingerprint,
        "findings": [
            {
                "line": finding.line,
                "tell_id": finding.tell_id,
                "category": str(finding.category),
                "feature_key": finding.feature_key,
                "direction": str(finding.direction),
                "message": finding.message,
            }
            for finding in report.findings
        ],
        "signature_gaps": [
            {"feature_key": gap.feature_key, "message": gap.message}
            for gap in report.signature_gaps
        ],
    }
    # Emit raw so Rich never interprets ``[...]`` in the content as markup
    # and mangles the JSON (e.g. a finding message containing brackets).
    typer.echo(json.dumps(payload, indent=2))


@app.command(name="voice-check")
def voice_check(
    file: Path = typer.Argument(..., help="Markdown file to score against your voice"),
    vault: Path | None = typer.Option(None, "--vault", help="Obsidian vault path"),
    max_distance: float | None = typer.Option(
        None,
        "--max-distance",
        help=(
            "Voice-distance ceiling. A file whose distance exceeds this is "
            "reported as diverging; the command never fails on it. When "
            "omitted, defaults to the vault's configured "
            "voice_distance_upper (the ceiling creek draft and creek lint "
            "report against)."
        ),
    ),
    json_out: bool = typer.Option(
        False,
        "--json",
        help="Emit a machine-readable JSON object instead of a text summary.",
    ),
) -> None:
    """Score a markdown FILE against the vault voice fingerprint.

    Loads the vault's voice fingerprint (the persisted
    ``00-Creek-Meta/voice-fingerprint.json`` when present, otherwise built
    from self-authored fragments — the same artefact ``creek report --type
    fingerprint`` and ``creek draft`` consume), scans FILE's body, and
    prints the resulting ``voice_distance`` plus any divergence findings.

    The AI-style tells are report-only measurements (#2162): whether the
    file is in voice or diverges past ``--max-distance``, the command
    reports it and exits ``0``. It never fails on the measurement, so no
    pre-commit or CI hook can turn the tells into a gate. ``2`` means a
    missing file. When no fingerprint can be resolved (no persisted artefact
    and no eligible fragments) the command emits a notice pointing at
    ``creek report --type fingerprint`` and exits ``0``. The scan is fully
    offline; no LLM or consent is involved.
    """
    from creek.generate.ai_style.scanner import scan_file_text

    if not file.exists():
        console.print(f"[red]File not found: {file}[/red]")
        raise typer.Exit(code=2)

    vault_path = _resolve_vault(vault)
    # From the RESOLVED root, not the raw ``--vault`` argument. With ``--vault``
    # omitted, ``_load_config_for_vault(vault)`` falls through to the cwd while
    # ``_resolve_vault`` has already named the vault the corpus comes from — so
    # the config and the fragments would come from two different vaults. Same
    # hazard ``_report_voice`` documents and re-resolves against.
    config = _load_config_for_vault(vault_path)
    ai_style = config.ai_style
    # Resolve the ceiling from THIS vault's config at call time so a per-vault
    # voice_distance_upper override is honoured; an explicit flag still wins.
    effective_max_distance = (
        max_distance if max_distance is not None else ai_style.voice_distance_upper
    )
    fingerprint = _resolve_voice_fingerprint(
        vault_path,
        ai_style,
        audience_weighting=config.voice_audience_weighting,
    )

    if fingerprint.fragment_count == 0:
        console.print(
            "[yellow]No voice fingerprint available (no persisted "
            "artefact and no self-authored fragments). Run "
            "[bold]creek report --type fingerprint[/bold] to build one. "
            "Skipping the check.[/yellow]",
        )
        return

    report = scan_file_text(
        file.read_text(encoding="utf-8"),
        fingerprint=fingerprint,
        config=ai_style,
    )
    in_voice = report.voice_distance <= effective_max_distance

    if json_out:
        _emit_voice_check_json(
            target=file,
            report=report,
            in_voice=in_voice,
            max_distance=effective_max_distance,
        )
    else:
        _print_voice_check_summary(
            report=report,
            in_voice=in_voice,
            max_distance=effective_max_distance,
        )


@app.command(name="voice-authenticity")
def voice_authenticity(
    vault: Path | None = typer.Option(None, "--vault", help="Obsidian vault path"),
    draft: Path | None = typer.Option(
        None,
        "--draft",
        help=(
            "Optional drafted essay to audit. Reads its voice-fidelity "
            "attestation (voice_distance) from the frontmatter for the "
            "de-slop sub-score."
        ),
    ),
    json_out: bool = typer.Option(
        False,
        "--json",
        help="Emit a machine-readable JSON object instead of a text summary.",
    ),
) -> None:
    """Audit a vault's voice corpus (and optionally a draft) for authenticity.

    Read-only diagnostic that makes three voice defects observable:

    * **audience mix** — the voice-eligible corpus bucketed by privacy tier
      (and whether graduated audience weighting is active yet);
    * **AI-corpus leak** — the fraction of eligible fragments that are
      ``claude`` / ``chatgpt`` ingests (these leak into the voice corpus
      today);
    * **de-slop** — when ``--draft`` is given, whether the AI-mannerism guard
      left a ``voice_distance`` attestation and how many residual findings
      it recorded.

    The command mutates nothing and always exits ``0`` on success; a missing
    ``--draft`` file exits ``2``.
    """
    from creek.generate.voice_authenticity import build_voice_authenticity_report

    vault_path = _resolve_vault(vault)
    if draft is not None and not draft.exists():
        console.print(f"[red]Draft not found: {draft}[/red]")
        raise typer.Exit(code=2)

    report = build_voice_authenticity_report(vault_path, draft_path=draft)

    if json_out:
        # Emit raw so Rich never interprets ``[...]`` in the content as markup.
        typer.echo(report.to_json())
    else:
        console.print(report.summary_line(), markup=False)


def _report_paradox(vault_path: Path, override: PrivacyTierOverride) -> None:
    """Write Paradox notes for contradictory fragment pairs (#711).

    Candidate pairs are fragments whose cached embeddings lie close; a model
    judges which contradict and names the tension (#2160), one neutral note
    per paradox into ``10-Liminal/Paradoxes/``. Idempotent: the generator
    skips pairs an existing note already records (#1320). With no cached
    vectors or no model the command says so and exits 1, writing nothing.

    Any pre-#1320 duplicate copies already in the vault are reported through
    ``on_warning`` as they are detected, before the empty/success line, and are
    never deleted.

    Args:
        vault_path: Vault root.
        override: The ``--include-tier`` ceiling, threaded into the
            generator (#2241) as MCP ``creek.report`` threads its own.
    """
    from creek.generate.liminal_judge import (
        LiminalJudgmentRefusedError,
        liminal_judge_from_config,
    )
    from creek.generate.paradox import (
        ParadoxEmbeddingsUnavailableError,
        generate_paradoxes,
    )

    config = _load_config_for_vault(vault_path)
    try:
        written = generate_paradoxes(
            vault_path,
            config.embeddings,
            judge=liminal_judge_from_config(config),
            cross_level=config.lint.paradox_cross_level,
            on_warning=_print_advisory,
            override=override,
        )
    except ParadoxEmbeddingsUnavailableError as exc:
        console.print(f"[red]No paradox notes generated: {exc}.[/red]")
        raise typer.Exit(code=1) from None
    except LiminalJudgmentRefusedError as refusal:
        _refuse_liminal_judgment("Paradox", refusal)
    if not written:
        # Deliberately covers both empty cases: no contradictory pair exists,
        # and every pair that exists is already recorded. `generate_paradoxes`
        # returns `[]` for both and the difference does not change what the
        # operator should do — the notes they want are in the folder either way.
        console.print(nothing_written("paradox"), style="yellow")
        return
    console.print(
        f"[bold green]Paradox notes generated ({len(written)}) "
        f"in 10-Liminal/Paradoxes/[/bold green]",
    )


def _report_synchronicity(vault_path: Path, override: PrivacyTierOverride) -> None:
    """Write Synchronicity notes for surprising cross-source resonances (#711).

    Wires the implemented ``SynchronicityDetector`` to a runnable command: loads
    embeddings, computes resonances, keeps cross-source >0.9-similarity
    >30-day pairs as candidates, asks the vault's ``classification`` model
    which are meaningful coincidences (#2238), and writes one note per
    coincidence into ``10-Liminal/Synchronicities/``. Idempotent. With no
    cached vectors or no model the command says so and exits 1, writing nothing.

    Args:
        vault_path: Vault root.
        override: The ``--include-tier`` ceiling, threaded into the
            generator (#2241) as MCP ``creek.report`` threads its own.
    """
    from creek.generate.liminal_judge import (
        LiminalJudgmentRefusedError,
        liminal_judge_from_config,
    )
    from creek.generate.synchronicity import (
        SynchronicityEmbeddingsUnavailableError,
        generate_synchronicities,
    )

    config = _load_config_for_vault(vault_path)
    try:
        written = generate_synchronicities(
            vault_path,
            config.embeddings,
            judge=liminal_judge_from_config(config),
            override=override,
        )
    except SynchronicityEmbeddingsUnavailableError as exc:
        console.print(f"[red]No synchronicity notes generated: {exc}.[/red]")
        raise typer.Exit(code=1) from None
    except LiminalJudgmentRefusedError as refusal:
        _refuse_liminal_judgment("Synchronicity", refusal)
    if not written:
        console.print(nothing_written("synchronicity"), style="yellow")
        return
    console.print(
        f"[bold green]Synchronicity notes generated ({len(written)}) "
        f"in 10-Liminal/Synchronicities/[/bold green]",
    )


_REPORT_DISPATCH: dict[str, Callable[[Path, PrivacyTierOverride], None]] = {
    "tags": _report_tags,
    "unnamed": _report_unnamed,
    "voice": _report_voice,
    "fingerprint": _report_fingerprint,
    "decisions": _report_decisions,
    "lexicon": _report_lexicon,
    "rhetorical-patterns": _report_rhetorical_patterns,
    "mode-profiles": _report_mode_profiles,
    "paradox": _report_paradox,
    "synchronicity": _report_synchronicity,
}


@app.command()
def report(
    type: str | None = typer.Option(None, help="Report type"),
    period: str | None = typer.Option(None, help="Report period"),
    vault: Path | None = typer.Option(None, help="Obsidian vault path"),
    include_tier: str | None = typer.Option(
        None,
        "--include-tier",
        help=_REPORT_INCLUDE_TIER_HELP,
    ),
) -> None:
    """Generate reports on vault state.

    Privacy override audit: ``report`` flows iterate vault content
    internally (per-week digests, per-register profiles, …) rather
    than operating on a caller-supplied fragment list, so the audit
    entry is **invocation-level** and intentionally carries an empty
    ``fragment_ids`` list. The ``command`` field encodes the report
    type (e.g. ``"report.unnamed"``) so operators can still trace
    *which* report was elevated, even though per-fragment scope is
    not available. ``mine`` and ``draft`` audit *after* the handler
    runs because the IDs are derived from mining seeds.
    """
    config = _load_config_for_vault(vault)
    vault_path = vault or config.vault_path
    override = _parse_include_tier(include_tier)
    # NB (#968): this audits the *flag*, not the effective ceiling, and the
    # shared ``override_elevates`` helper reads backwards on this surface —
    # it was built for ``mine``/``author``, where the flag WIDENS, whereas on
    # ``report`` the flag NARROWS. It answers ``False`` for both ``None`` and
    # ``OPEN``, so a bare ``creek report`` (unfiltered, the widest scan there
    # is) and a typed ``--include-tier open`` (the narrowest) are alike
    # unaudited and indistinguishable in the log. Pinned by
    # ``tests/test_cli_privacy.py::test_report_voice_include_tier_open_writes_no_audit``
    # and tracked as issue #1218 — not fixed in place because auditing the
    # resolved ceiling here fires before ``--type`` is validated, turning the
    # #716 unknown-type exit-2 into an OSError on an unwritable vault path
    # (``tests/test_cli.py::test_report_command``), so the fix is a reordering
    # plus an audit-volume decision, not a one-line swap.
    _audit_privacy_override_if_needed(
        vault_path=vault_path,
        command=f"report.{type}" if type else "report",
        override=override,
        fragment_ids=[],
    )

    handler = _REPORT_DISPATCH.get(type or "")
    if handler is not None:
        # An absent ``--include-tier`` means *unfiltered* here, not ``open``
        # (#968) — see ``_REPORT_INCLUDE_TIER_HELP``. On ``report`` the flag
        # narrows rather than widens.
        handler(vault_path, override or PrivacyTierOverride.ALL)
        return
    if type == "wavelength":
        _report_wavelength(vault_path, period, override or PrivacyTierOverride.ALL)
        return
    # Unknown/missing type: fail loudly with the valid list, not a no-op (#716).
    # The list comes from :data:`creek.surface_modes.REPORT_TYPES`, the one
    # declaration ``creek.report`` reads too (#1253), rather than from
    # ``_REPORT_DISPATCH`` plus a hand-appended ``"wavelength"``.
    valid = ", ".join(REPORT_TYPES)
    if type is None:
        console.print(f"[red]--type is required. Valid types: {valid}.[/red]")
    else:
        # escape the operator-supplied value so it can't inject Rich markup.
        console.print(
            f"[red]Unknown report type '{escape(str(type))}'. "
            f"Valid types: {valid}.[/red]",
        )
    raise typer.Exit(code=2)


@app.command()
def state(
    vault: Path | None = typer.Option(None, help="Obsidian vault path"),
    include_tier: str | None = typer.Option(
        None,
        "--include-tier",
        help=_REPORT_INCLUDE_TIER_HELP,
    ),
) -> None:
    """Render ``00-Creek-Meta/State/<iso-week>.md`` audit report.

    The command is a *view* over the compiled vault layer — it never
    re-runs classification, linking, or compile. It reads existing
    fragments, threads, eddies, praxis, synchronicities, and the most
    recent ``run-summary.jsonl`` line, and writes a single markdown
    document organised in eleven sections (wavelength snapshot, vault
    summary, pre-LLM yield, liminal watch, active eddies, active threads,
    surprising connections, hyperedges, drift warnings, suggested
    questions, lint summary). ``latest.md`` next to the ISO-week file
    always points at the most recent report.

    ``--include-tier`` runs the same way round as it does on ``report``
    (#968): omitting it leaves the render **unfiltered**, because the CLI
    operator is the vault owner, and supplying it NARROWS what the artifact may
    contain. It is also half of the documented upgrade path for a pre-#969
    ``latest.md``: ``creek state --include-tier open`` re-renders and
    re-stamps so an ``open``-ceiling MCP reader stops being refused.

    Privacy override audit: the entry is written only when the flag was
    **explicitly supplied**. ``override_elevates`` answers ``True`` for
    ``PrivacyTierOverride.ALL``, so auditing the resolved ceiling would write a
    line on every bare ``creek state`` — the loudest possible record of the one
    case where the operator asked for nothing. Like ``report``'s, the entry is
    invocation-level and its ``fragment_ids`` list is always empty (#1281): the
    render is mostly counts and rankings over the whole vault, so no list of
    fragments would describe what it drew on.
    """
    from creek.generate.state import StateReportGenerator

    override = _parse_include_tier(include_tier)
    vault_path = _resolve_vault(vault)
    if include_tier is not None:
        _audit_privacy_override_if_needed(
            vault_path=vault_path,
            command="state",
            override=override,
            fragment_ids=[],
        )
    written = StateReportGenerator(
        vault_path=vault_path,
        override=override or PrivacyTierOverride.ALL,
        similarity=_state_similarity(vault),
    ).write()
    console.print(f"[bold green]State report written: {written}[/bold green]")


@app.command(name="state-budget")
def state_budget(
    vault: Path | None = typer.Option(None, help="Obsidian vault path"),
) -> None:
    """Verify ``00-Creek-Meta/State/latest.md`` is within its size budget.

    The audit report is the session-start context for CrawDad and Claude
    Code — it must fit in a single context window. This command checks
    the rendered ``latest.md`` against the 50,000-token budget and exits
    non-zero when the budget is exceeded. A missing report (e.g. CI
    without a populated vault) is treated as a pass.
    """
    from creek.generate.state_budget import check_budget

    vault_path = _resolve_vault(vault)
    latest = vault_path / "00-Creek-Meta" / "State" / "latest.md"
    result = check_budget(latest)
    if result.ok:
        console.print(f"[bold green]{result.message}[/bold green]")
        return
    console.print(f"[bold red]{result.message}[/bold red]")
    raise typer.Exit(code=1)


@app.command()
def lint(
    check: list[str] | None = typer.Option(
        None,
        "--check",
        help=(
            # Kept in step with creek.lint.ALL_CHECKS by
            # test_lint.py::test_the_check_help_string_lists_every_check.
            # Restated rather than rendered because `creek.lint` is imported
            # lazily inside the command bodies to keep CLI startup fast, and
            # a module-level import here would undo that.
            "Run only this check (repeatable). Names: paradox, unnamed, "
            "synchronicity, compost, tags, broken-links, orphan-compiled, "
            "skill-size, draft-grounding, voice-fidelity, unparseable, "
            "nonstring-id, ancestry, root-hygiene, decision-source, "
            "duplicate-source, stale-skills, privacy-level."
        ),
    ),
    since: str | None = typer.Option(
        None,
        "--since",
        help="Incremental window: 7d, 1w, 1mo, 30d.",
    ),
    vault: Path | None = typer.Option(None, help="Obsidian vault path"),
) -> None:
    """Run unified vault hygiene checks.

    Default behaviour runs all deterministic checks. Pass ``--since`` to
    also run the semantic checks (paradox, synchronicity, unnamed) over
    the same window. Pass one or more ``--check NAME`` to run only the
    named checks. Lint never resolves paradoxes, never auto-creates
    compiled pages, and never deletes orphan fragments — those are the
    load-bearing rules pinned by the hygiene suite.
    """
    from creek.lint import LintRunner, parse_since

    config = _load_config_for_vault(vault)
    vault_path = vault or config.vault_path
    since_dt = None
    if since is not None:
        try:
            since_dt = parse_since(since)
        except ValueError as exc:
            console.print(f"[red]{exc}[/red]")
            raise typer.Exit(code=2) from exc
    runner_ = LintRunner(
        vault_path=vault_path,
        since=since_dt,
        since_text=since,
    )
    try:
        report = runner_.run(checks=list(check) if check else None)
    except ValueError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=2) from exc
    written = runner_.write(report)
    console.print(f"[bold green]Lint report written: {written}[/bold green]")


@app.command()
def review(
    vault: Path | None = typer.Option(None, help="Obsidian vault path"),
    list_only: bool = typer.Option(
        False,
        "--list",
        help="Print pending review queue items and exit (non-interactive).",
    ),
) -> None:
    """Walk the review queue and persist accept/override/defer decisions.

    Prints each fragment that needs review, then prompts for one of:

    * ``a`` — accept the current classification (writes
      ``classification.method: manual``).
    * ``o`` — override; the operator types a new primary frequency.
    * ``d`` — defer (skip without changes).
    * ``q`` — quit.

    Pass ``--list`` to dump the queue without prompting; useful in CI
    or when scripting around the queue.
    """
    vault_path = _resolve_vault(vault)

    from creek.classify.review_runner import (
        ReviewQueueRunner,
        format_review_summary,
    )

    runner = ReviewQueueRunner(vault_path=vault_path, console=console)
    pending = runner.list_pending()

    if not pending:
        console.print("[green]Review queue is empty.[/green]")
        return

    if list_only:
        for entry in pending:
            console.print(format_review_summary(entry))
        return

    summary = runner.run_interactive(pending)
    console.print(
        f"[bold green]Review complete: {summary.accepted} accepted, "
        f"{summary.overridden} overridden, {summary.deferred} deferred.[/bold green]",
    )
    if summary.errors:
        console.print(f"[yellow]Errors: {len(summary.errors)}[/yellow]")
        for err in summary.errors:
            console.print(f"  [dim]{err}[/dim]")


def _gdrive_revoke(config: CreekConfig) -> None:
    """Run the SEC-008 OAuth token revocation flow and report the outcome.

    Delegates to :func:`creek.ingest.gdrive.revoke_token`, then prints a
    clear summary so the operator can see whether a follow-up step
    (visiting Google's revocation page manually) is required.

    Args:
        config: The configuration naming the token file to revoke.
    """
    from creek.ingest.gdrive import revoke_token

    result = revoke_token(config.google_drive)
    token_path = config.google_drive.token_file
    if not result.token_file_existed:
        console.print(
            f"[yellow]No cached token at {token_path}; nothing to revoke.[/yellow]",
        )
        return
    if result.token_file_removed:
        console.print(f"[green]Token file removed: {token_path}[/green]")
    else:
        console.print(
            f"[red]Could not remove token file at {token_path}; "
            "check filesystem permissions.[/red]",
        )
    if result.remote_revoked:
        console.print("[green]Remote token revoked at Google.[/green]")
    else:
        # `revoke_token` always populates `result.error` when
        # `remote_revoked` is False, so no `or`-fallback is needed.
        console.print(
            f"[yellow]Local token erased, but remote revocation did not "
            f"confirm: {result.error}. Visit "
            f"https://myaccount.google.com/permissions to revoke "
            f"manually if needed.[/yellow]",
        )


def _gdrive_check(config: CreekConfig) -> None:
    """Run the read-only Drive doctor and print a secret-free report.

    Reports credentials/token presence, local token validity, optional-
    library availability, and a dry-run reachability listing. Downloads
    nothing and triggers no OAuth browser flow; when no locally-valid
    token is present the live probe is skipped so nothing egresses
    (issue #681). The report surfaces only paths and derived status —
    never a token, refresh token, or client secret.

    Args:
        config: The configuration naming the credentials and token to check.
    """
    from creek.ingest.gdrive import GoogleApiDriveClient, check_drive

    client = GoogleApiDriveClient(config.google_drive)
    report = check_drive(config.google_drive, client=client)
    for line in report.notes:
        console.print(line)
    if report.drive_reachable is None:
        console.print(
            "\n[dim]No network calls were made. Nothing was downloaded.[/dim]",
        )
    else:
        console.print(
            "\n[dim]Read-only listing only. Nothing was downloaded.[/dim]",
        )


def _render_download_outcome(result: DownloadResult, staging_dir: Path) -> None:
    """Account for every file the Drive listing offered (#1372).

    Downloaded + skipped + failed is :attr:`DownloadResult.attempted`, i.e.
    the whole listing. Until this existed the line reported only the first
    two, so a three-file listing where two downloads failed printed
    ``Downloaded 1 / Skipped 0`` — indistinguishable from a listing that only
    ever held one file, and the two lost files were named nowhere.

    Extracted rather than inlined so the handler that calls it stays under
    the cyclomatic-complexity gate: it already carries the mode-selection
    branches and the broad Drive ``except``.

    Args:
        result: The outcome of the connector's fetch.
        staging_dir: Where the files were mirrored, echoed for the operator.
    """
    console.print(
        f"[bold green]Downloaded {len(result.downloaded)} / "
        f"Skipped {len(result.skipped)} (unchanged) / "
        f"Failed {len(result.errors)} files to "
        f"{staging_dir}[/bold green]",
    )
    for line in result.failure_lines:
        # Escaped for the same reason as the sync-path render: the line leads
        # with a remote-supplied file name, and an unbalanced Rich tag inside
        # one would abort the command instead of reporting the failure.
        console.print(f"  [yellow]{escape(line)}[/yellow]")


def _download_is_total_failure(result: DownloadResult) -> bool:
    """Return ``True`` when a download listed files and landed none (#1372).

    Every listed file errored and none was already up to date, so the staging
    directory gained nothing: a schedule chaining ``creek gdrive --download &&
    creek ingest ...`` would otherwise march on and report success over an
    empty directory.

    The ``not result.skipped`` term is the load-bearing one. The predicate
    that looks natural — errors and nothing downloaded — declares total
    failure on a routine warm incremental tick, where *every* healthy file is
    reported as skipped rather than downloaded; one 403 among two up-to-date
    files would then make a healthy scheduled unit look failed every thirty
    minutes. Partial failure stays exit 0 and is discoverable from the
    ``Failed`` count :func:`_render_download_outcome` prints.

    Kept out of the caller so the handler stays inside the complexity gate:
    a three-term predicate inline pushes ``gdrive`` past it.

    Args:
        result: The outcome of the connector's fetch.

    Returns:
        Whether the run should exit non-zero.
    """
    return bool(result.errors) and not result.downloaded and not result.skipped


def _gdrive_download(config: CreekConfig, staging: Path | None) -> None:
    """Implement ``creek gdrive --download``.

    Args:
        config: The configuration naming the credentials, token and default
            staging directory.
        staging: The ``--staging`` override, or ``None`` for the configured
            directory.

    Raises:
        typer.Exit: With code ``1`` when the Google client is missing, the
            download fails, or every file in a non-empty listing failed.
    """
    staging_dir = (
        staging if staging is not None else Path(config.google_drive.staging_dir)
    )

    from creek.ingest.gdrive import GoogleApiDriveClient, build_drive_connector

    client = GoogleApiDriveClient(config.google_drive)
    if not client.is_available():
        console.print(
            "[red]Google API client unavailable; cannot download from Drive. "
            "Install with `pip install google-api-python-client "
            "google-auth-oauthlib`.[/red]",
        )
        raise typer.Exit(code=1)

    # Route the download through the source-agnostic connector (#683); fetch_to
    # delegates to download_all, so observable behaviour is unchanged.
    connector = build_drive_connector(
        config.google_drive, client=client, staging=staging_dir
    )
    try:
        result = connector.fetch_to(staging_dir)
    except Exception as exc:
        # Drive surface includes GoogleApiUnavailableError (missing
        # optional deps), HttpError (quota / rate limit / revoked
        # token), network IOErrors, and OAuth failures. We can't
        # import googleapiclient.errors at module top-level since
        # it's optional, so catch broadly here and present a clean
        # message rather than a raw traceback.
        console.print(f"[red]Google Drive download failed: {exc}[/red]")
        raise typer.Exit(code=1) from exc

    _render_download_outcome(result, staging_dir)
    # Non-zero only when the listing was non-empty and NOTHING landed — see
    # the predicate's docstring for why a partial failure must stay exit 0.
    if _download_is_total_failure(result):
        raise typer.Exit(code=1)


@app.command()
def gdrive(
    download: bool = typer.Option(False, help="Download from Google Drive"),
    revoke: bool = typer.Option(
        False,
        "--revoke",
        help="Revoke the cached OAuth token and delete the local token file",
    ),
    check: bool = typer.Option(
        False,
        "--check",
        help="Read-only doctor: report auth/token/reachability, download nothing",
    ),
    staging: Path | None = typer.Option(None, help="Staging directory"),
    vault: Path | None = typer.Option(None, help="Obsidian vault path"),
) -> None:
    """Download from Google Drive, revoke the token, or run the doctor.

    ``--download`` mirrors files into a local staging directory
    (read-only; subsequent runs are incremental). ``--revoke`` runs the
    SEC-008 hygiene path: it best-effort calls Google's revocation
    endpoint, then erases the local token file with a zero-byte pass
    before unlinking. ``--check`` is a read-only doctor (issue #681): it
    reports credentials/token presence, local token validity, library
    availability, and a dry-run reachability listing — downloading
    nothing and triggering no OAuth flow. The three flags are mutually
    exclusive.

    ``--vault`` picks whose ``creek_config.yaml`` names the credentials,
    token and staging directory. Without it they come from the working
    directory's own config.

    First ``--download`` run opens a browser for OAuth authorisation;
    the refresh token is cached at ``GoogleDriveConfig.token_file``
    (mode ``0o600``) so subsequent runs are non-interactive.
    """
    if sum([download, revoke, check]) > 1:
        console.print(
            "[red]Specify exactly one of --download, --revoke, or --check.[/red]",
        )
        raise typer.Exit(code=2)
    if not (download or revoke or check):
        console.print(
            "[yellow]Nothing to do. Pass --download, --revoke, or --check.[/yellow]",
        )
        return

    # The raw flag, not ``_resolve_vault``'s answer: with the flag omitted this
    # must stay the working directory's config, as it always was (#1571).
    config = _load_config_for_vault(vault)
    if check:
        _gdrive_check(config)
        return
    if revoke:
        _gdrive_revoke(config)
        return

    _gdrive_download(config, staging)


@skills_app.command("generate")
def skills_generate(
    generate: bool = typer.Option(False, help="Generate voice skill files"),
    vault: Path | None = typer.Option(None, help="Obsidian vault path"),
    output: Path | None = typer.Option(None, help="Output path"),
    include_tier: str | None = typer.Option(
        None,
        "--include-tier",
        help=_INCLUDE_TIER_HELP,
    ),
    signature_only: bool = typer.Option(
        False,
        "--signature-only",
        help=(
            "Emit the signature-only variant (.SIGNATURE.md): abstract "
            "voice patterns only, no quoted exemplar passages from "
            "user writing. Coexists with the legacy .SKILL.md tree "
            "(issue #353)."
        ),
    ),
) -> None:
    """Generate the Voice Skill Tree (Section 11.4).

    Writes a tree of skill files under *output* (default
    ``<vault>/creek-skills``) covering frequencies, phases, modes,
    registers, threads, eddies, and two meta skills. The default
    variant emits ``.SKILL.md`` files that include quoted exemplar
    passages harvested from the vault. With ``--signature-only``,
    ``.SIGNATURE.md`` files are emitted instead — same voice patterns,
    anti-patterns, and writing instructions but zero quoted user
    content. The two variants can coexist in the same output directory.

    Each run replaces the earlier tree of its own variant: a skill file an
    earlier run wrote and this one did not is removed. Skills you wrote
    yourself are left alone.
    """
    override = _parse_include_tier(include_tier)
    # The override now *gates the corpus* (#971): it is threaded into
    # SkillTreeGenerator below as a hard rank cutoff, so a personal or
    # unclassified fragment contributes no exemplar until the operator
    # widens the ceiling. ``allow_intimate`` is deliberately NOT derived from
    # this flag: ``creek/templates/skills/privacy-tier.SKILL.md`` rule 1
    # promises that "even with --include-tier intimate, intimate fragments
    # contribute to the voice-skill tree only when the human has explicitly
    # opted in (SkillTreeGenerator(allow_intimate=True) and consent on file).
    # The tier flag alone is not enough." Wiring consent to the flag would be
    # a strict loosening of a shipped promise, so consent stays a
    # Python-API-only opt-in.
    vault_path = _resolve_vault(vault)
    if not generate:
        # Nothing was read, so the empty scope is the truth. The entry is
        # still written, because the ceiling was still raised.
        _audit_privacy_override_if_needed(
            vault_path=vault_path,
            command="skills",
            override=override,
            fragment_ids=[],
        )
        console.print(
            "[yellow]Pass --generate to create the Voice Skill Tree.[/yellow]",
        )
        return

    from creek.generate.skills import SkillTreeGenerator

    output_dir = output if output is not None else vault_path / "creek-skills"
    written = SkillTreeGenerator(
        signature_only=signature_only,
        override=override,
    ).generate_and_record(
        vault_path,
        output_dir,
        command="skills",
        operator=_operator_identity(),
    )
    variant_label = "signature-only" if signature_only else "exemplar-bearing"
    console.print(
        f"[bold green]Voice Skill Tree generated ({len(written)} "
        f"{variant_label} files) at {output_dir}[/bold green]",
    )
    # ``override_elevates`` is False for exactly None and OPEN — the two
    # spellings of the default ceiling — so the hint reaches the operator who
    # has not yet widened it and stays out of the way of the one who has.
    # ``signature_only`` suppresses it outright rather than qualifying it: that
    # mode drops every exemplar in ``_maybe_pick_exemplars`` before any tier is
    # consulted, so the ceiling is inert and the advertised remedy would
    # produce a byte-identical tree (PR #1286 review). There is no true
    # rewording to fall back on, and the confusion the hint exists to prevent
    # cannot arise here: the operator asked for zero exemplars and the success
    # line above says "signature-only" back to them.
    if not signature_only and not override_elevates(override):
        console.print(_SKILLS_DEFAULT_CEILING_HINT)


@skills_app.command("sync")
def skills_sync(
    vault: Path = typer.Option(
        ...,
        "--vault",
        help="Vault root whose schema-skill tree should be re-deployed.",
    ),
    force: bool = typer.Option(
        False,
        "--force",
        help=(
            "Overwrite locally-modified skill files, keeping your version "
            "alongside as <name>.bak. A later --force overwrites that "
            "backup."
        ),
    ),
) -> None:
    """Re-deploy the canonical schema-skill tree into ``<vault>/00-Creek-Meta/Skills/``.

    Pulls upstream changes to both classes of canonical skill file after
    upgrading ``creek-tools``: the flat schema skills
    (``creek/templates/skills/*.SKILL.md``) and the medium contracts
    (``creek/templates/skills/mediums/*.MEDIUM.md``). Local edits to
    either class block the overwrite unless ``--force`` is passed.
    """
    from creek.scaffold import DriftedSkillsError, deploy_skills

    try:
        deployment = deploy_skills(vault, force=force)
    except DriftedSkillsError as exc:
        _print_skill_drift_refusal(
            exc.labels,
            verb="sync",
            remedy=f"creek skills sync --vault {vault} --force",
            whole_deployment=False,
        )
        raise typer.Exit(code=1) from exc

    console.print(
        f"[bold green]Synced {deployment.written} skill file(s) to "
        f"{vault / '00-Creek-Meta' / 'Skills'}.[/bold green]",
    )
    for backup in deployment.preserved:
        console.print(f"[yellow]Kept your previous version at {backup}.[/yellow]")


def _warn_bypass_compiled(verb: str) -> None:
    """Emit a stderr warning when ``--bypass-compiled`` is set.

    The escape hatch lets an operator side-step the compiled-layer
    routing introduced in FEAT-004. Warning loudly is the contract:
    bypass should be a deliberate, visible choice, not silent.
    """
    print(
        f"[creek {verb}] WARNING: --bypass-compiled is set; "
        "the compiled-layer-first contract is being side-stepped.",
        file=sys.stderr,
    )


def _parse_phase(phase: str) -> Phase:
    """Parse a phase CLI argument, exiting with code 2 on unknown values.

    Args:
        phase: Raw phase string from the CLI.

    Returns:
        The parsed :class:`Phase` enum member.
    """
    from creek.models import Phase as _Phase

    try:
        return _Phase(phase.lower())
    except ValueError:
        console.print(
            f"[red]Unknown phase '{phase}'. "
            "Use one of: rising, peaking, withdrawal, diminishing, "
            "bottoming_out, restoration, unclassified.[/red]",
        )
        raise typer.Exit(code=2) from None


def _mining_similarity(config: CreekConfig) -> MiningSimilarity:
    """Return the vault's local embedding space for the idea miner (#2162).

    Args:
        config: The vault's configuration.

    Returns:
        The local sentence-transformer's space at its calibrated threshold;
        the model loads on first use.
    """
    return MiningSimilarity.of_linker(EmbeddingLinker(config.embeddings))


def _state_similarity(vault: Path | None) -> MiningSimilarity | None:
    """Return the vault's mining space, or ``None`` when its config cannot load.

    ``creek state`` is a view and must render on a broken config, as it always
    has; only ``## Suggested questions`` needs the space, and with none it says
    the questions are unavailable (#2162). The MCP twin is
    :func:`creek_mcp.tools.state._similarity`.

    Args:
        vault: Vault root from the command's ``--vault`` flag, or ``None``.

    Returns:
        The vault's local embedding space, or ``None``.
    """
    try:
        config = _load_config_for_vault(vault, warn_on_missing=False)
    except CONFIG_LOAD_FAILURES:
        return None
    return _mining_similarity(config)


@contextlib.contextmanager
def _exit_1_when_mining_cannot_embed() -> Iterator[None]:
    """Turn the miner's embedding refusal into one red line and exit 1 (#2162).

    Mining compares texts by embedding similarity and has no fallback: with
    no model it stops, naming the model and the remediation.

    Yields:
        Control to the mining call.

    Raises:
        typer.Exit: With code 1 when the embedding model is unavailable.
    """
    try:
        yield
    except EmbeddingModelUnavailableError as exc:
        console.print(f"[red]Mining aborted: {exc}[/red]")
        raise typer.Exit(code=1) from exc


@app.command()
def mine(
    vault: Path | None = typer.Option(None, help="Obsidian vault path"),
    phase: str = typer.Option(
        "unclassified",
        help=(
            "Current Archetypal Wavelength phase (rising, peaking, ...). "
            "Unclassified means the phase of your last four weeks of notes."
        ),
    ),
    limit: int = typer.Option(
        10,
        help="Maximum number of seeds to display (0 for all).",
    ),
    include_tier: str | None = typer.Option(
        None,
        "--include-tier",
        help=_INCLUDE_TIER_HELP,
    ),
    bypass_compiled: bool = typer.Option(
        False,
        "--bypass-compiled",
        help=(
            "Skip the compiled layer and read fragments directly. "
            "Documented escape hatch — emits a stderr warning."
        ),
    ),
) -> None:
    """Mine blog and essay ideas from the vault (Section 11.5).

    Runs every strategy - liminal cross-eddy, thread terminus, resonance
    chain, and wavelength-phase window - then prints a deduped,
    ranked table of :class:`IdeaSeed` records, the ones your notes hold first.

    By default the miner routes through the compiled layer first
    (Threads, Eddies, Frequency indexes) and falls back to fragments
    only when a compiled page is missing — appending a
    ``compile-needed`` entry to ``compile-gaps.jsonl`` for ``creek
    lint`` to surface later.
    """
    from creek.generate.mining import IdeaMiner

    config = _load_config_for_vault(vault)
    # Re-resolve so future _resolve_vault hooks apply regardless of source.
    vault_path = _resolve_vault(vault if vault is not None else config.vault_path)
    current_phase = _parse_phase(phase)
    override = _parse_include_tier(include_tier)
    if bypass_compiled:
        _warn_bypass_compiled("mine")
    with _exit_1_when_mining_cannot_embed():
        report = IdeaMiner(
            similarity=_mining_similarity(config),
            privacy_override=override,
            bypass_compiled=bypass_compiled,
            min_thread_fragments=config.mining.min_thread_fragments,
            min_chain_length=config.mining.min_chain_length,
            similarity_resonance=config.mining.similarity_resonance,
        ).mine_all_with_report(
            vault_path,
            current_phase=current_phase,
        )
    seeds = list(report.seeds)
    fragment_ids = sorted({fid for seed in seeds for fid in seed.source_fragments})
    _audit_privacy_override_if_needed(
        vault_path=vault_path,
        command="mine",
        override=override,
        fragment_ids=fragment_ids,
    )
    if not seeds:
        _print_no_seeds_diagnostic(report, vault_path=vault_path)
        return

    display = seeds if limit <= 0 else seeds[:limit]
    table = Table(title=f"Idea seeds ({len(display)} of {len(seeds)})")
    table.add_column("Strategy")
    table.add_column("Title")
    table.add_column("Score", justify="right")
    for seed in display:
        table.add_row(seed.strategy.value, seed.title, f"{seed.score:.2f}")
    console.print(table)


def _print_no_seeds_diagnostic(
    report: MiningRunReport,
    *,
    vault_path: Path,
) -> None:
    """Print a per-strategy breakdown when no seeds surfaced.

    Each strategy reports its own score/threshold in its own units
    (fragment counts, component sizes, Jaccard similarity, binary
    gates) so the operator can read across them without conversion.
    Points at ``compile-gaps.jsonl`` for fallback breadcrumbs.
    """
    from creek.generate.mining import COMPILE_GAPS_LOG_RELPATH

    n_strategies = len(report.diagnostics)
    gaps_path = vault_path / COMPILE_GAPS_LOG_RELPATH
    lines = [
        f"[yellow]No idea seeds surfaced. Per-strategy breakdown "
        f"({n_strategies} strategies):[/yellow]",
    ]
    for diag in report.diagnostics:
        suffix = f" — {diag.fallback_reason}" if diag.fallback_reason else ""
        lines.append(
            f"  [yellow]{diag.strategy.value:<20}"
            f" {diag.candidates_considered} considered,"
            f" {diag.candidates_kept} kept"
            f" (top score {diag.top_score:.2f} /"
            f" threshold {diag.threshold:.2f}){suffix}[/yellow]",
        )
    lines.append(f"[yellow]See {gaps_path} for fallback breadcrumbs.[/yellow]")
    console.print("\n".join(lines))


def _read_voice_core(path: Path | None) -> str:
    """Read a voice-core text file, exiting 2 on read errors.

    Args:
        path: Optional path to a voice-core text file.

    Returns:
        The file contents, or the empty string when *path* is ``None``.

    Raises:
        typer.Exit: With code 2 when the file cannot be read.
    """
    if path is None:
        return ""
    try:
        return path.read_text(encoding="utf-8")
    except OSError as exc:
        console.print(f"[red]Could not read --voice-core {path}: {exc}[/red]")
        raise typer.Exit(code=2) from exc


@functools.cache
def _aptitude_frequency_labels() -> dict[str, str]:
    """Return ``{label: Frequency.value}`` derived from ``FREQUENCY_NAMES``.

    Each entry in :data:`creek.generate.indexes.FREQUENCY_NAMES` is a
    slash-separated pair (e.g. ``"Self-Love/Power"``); this helper
    splits, lowercases, and registers each half plus hyphen /
    underscore / no-separator variants so the CLI accepts every
    canonical UI label without a hand-maintained duplicate. Lazily
    computed and cached so the import graph stays shallow at CLI
    cold-start. The returned dict is module-private; callers should
    treat it as read-only.
    """
    from creek.generate.indexes import FREQUENCY_NAMES

    labels: dict[str, str] = {}
    for freq, name in FREQUENCY_NAMES.items():
        for part in name.split("/"):
            normalised = part.strip().lower()
            labels[normalised] = freq.value
            if "-" in normalised:
                labels[normalised.replace("-", "_")] = freq.value
                labels[normalised.replace("-", "")] = freq.value
    return labels


def _parse_seed_frequency(value: str | None) -> tuple[Frequency, ...]:
    """Parse ``--seed-frequency`` into a one-tuple of :class:`Frequency`.

    Returns an empty tuple when *value* is ``None``. Accepts both the
    ``F1``..``F10`` codes and the human-readable APTITUDE labels
    (``agency``, ``receptivity``, ``self-love``, …); unknown values
    exit with code 2 listing the valid options.
    """
    from creek.models import Frequency

    if value is None:
        return ()
    aliases = _aptitude_frequency_labels()
    normalised = value.strip().lower().replace(" ", "")
    canonical = aliases.get(normalised)
    raw = canonical if canonical is not None else value.strip().upper()
    try:
        return (Frequency(raw),)
    except ValueError as exc:
        codes = ", ".join(f.value for f in Frequency if f != Frequency.UNCLASSIFIED)
        labels = ", ".join(sorted(aliases))
        console.print(
            f"[red]Unknown --seed-frequency {value!r}. "
            f"Valid codes: {codes}. "
            f"Valid labels: {labels}.[/red]",
        )
        raise typer.Exit(code=2) from exc


def _parse_seed_phase(value: str | None) -> tuple[Phase, ...]:
    """Parse ``--seed-phase`` into a one-tuple of :class:`Phase`."""
    if value is None:
        return ()
    return (_parse_phase(value),)


def _parse_seed_mode(value: str | None) -> tuple[Mode, ...]:
    """Parse ``--seed-mode`` into a one-tuple of :class:`Mode`.

    Unknown modes exit with code 2 listing the valid stances.
    """
    from creek.models import Mode

    if value is None:
        return ()
    try:
        return (Mode(value.strip().lower()),)
    except ValueError as exc:
        valid = ", ".join(m.value for m in Mode if m != Mode.UNCLASSIFIED)
        console.print(
            f"[red]Unknown --seed-mode {value!r}. Valid stances: {valid}.[/red]",
        )
        raise typer.Exit(code=2) from exc


def _build_seed_spec(
    *,
    seed_fragment: str | None,
    seed_topic: str | None,
    seed_frequency: str | None,
    seed_phase: str | None,
    seed_mode: str | None,
) -> SeedSpec | None:
    """Assemble a :class:`SeedSpec` from raw CLI args, or ``None`` if unused.

    Enforces the FEAT-032 mutual-exclusion rule before constructing
    the spec so the error message names CLI flags rather than dataclass
    fields. Returns ``None`` when no seed flag was passed so the caller
    can fall back to the default mining flow.
    """
    from creek.generate.drafts import SeedSpec

    if seed_fragment is not None:
        conflicts = [
            name
            for name, value in (
                ("--seed-topic", seed_topic),
                ("--seed-frequency", seed_frequency),
                ("--seed-phase", seed_phase),
                ("--seed-mode", seed_mode),
            )
            if value is not None
        ]
        if conflicts:
            console.print(
                f"[red]--seed-fragment is mutually exclusive with "
                f"{', '.join(conflicts)}.[/red]",
            )
            raise typer.Exit(code=2)
        return SeedSpec(fragment_id=seed_fragment.strip())

    frequencies = _parse_seed_frequency(seed_frequency)
    phases = _parse_seed_phase(seed_phase)
    modes = _parse_seed_mode(seed_mode)
    topic = seed_topic.strip() if seed_topic else None

    if not (topic or frequencies or phases or modes):
        return None
    return SeedSpec(
        topic=topic,
        frequencies=frequencies,
        phases=phases,
        modes=modes,
    )


def _own_computer_tier(config: CreekConfig) -> PrivacyTierOverride | None:
    """Return the tier a draft reads in full when its caller names none.

    The owner lets a model on their own computer read ``personal`` notes in
    full (#2550). Any other model gets their titles, as before.
    """
    from creek.classify.llm.local_boundary import runs_on_this_computer
    from creek.classify.llm.router import NON_INTIMATE_ROUTE

    stage = config.model_router.resolve("generation", NON_INTIMATE_ROUTE)
    return PrivacyTierOverride.PERSONAL if runs_on_this_computer(stage) else None


def _build_draft_llm_factory(
    config: CreekConfig,
    max_tokens: int | None = None,
) -> DraftLLMFactory:
    """Build the tier-keyed draft LLM factory for ``creek draft`` (#1031).

    Returns a factory rather than a client because the tier this call must
    be keyed with is not known here. ``creek draft`` resolves its source
    fragments inside :class:`~creek.generate.drafts.DraftGenerator` — mined
    seed, ``--seed-*`` spec, or per outline section — so the CLI has nothing
    to hand :meth:`~creek.classify.llm.router.ModelRouter.resolve` at build
    time, and the tier-less ``resolve`` it used to call switched off the
    ``Intimate``-never-cloud gate (#647) on the one draft path that puts
    whole fragment *bodies* in a prompt. The generator calls this back once
    it knows what a prompt carries; see
    :meth:`~creek.generate.drafts.DraftGenerator._bind_routing_tier`.

    The content tier alone, with no ceiling term — the CLI operator *is* the
    vault owner, so unlike ``creek_mcp.tools.draft`` there is no caller
    declaration to reconcile against. Modelling ``--include-tier all`` as a
    ceiling would be actively wrong: ``creek_mcp.tier_ceiling``'s
    ``CEILING_ROUTING_TIER[ALL]`` is ``INTIMATE``, which would pin every
    such draft to the local model no matter what the prompt actually holds.

    *config* is the **vault's** config, resolved by
    :func:`_load_config_for_vault`. The bare ``load_config()`` this used to
    call read the process's own config instead, so ``creek draft --vault
    <v>`` routed on whatever config the current working directory happened
    to expose and ignored the vault's routing policy entirely.

    Args:
        config: The vault-resolved configuration supplying both the router
            and the ``draft.max_tokens`` default, so the two cannot diverge.
        max_tokens: Explicit per-invocation token ceiling (the
            ``--max-tokens`` flag). ``None`` falls back to the loaded
            ``draft.max_tokens`` config, then to the provider's built-in
            default. The Ollama path ignores it.

    Returns:
        A ``(tier) -> (prompt) -> DraftLLMResponse`` factory ready to feed
        to :class:`DraftGenerator` as ``llm_factory``. Clients are cached
        per tier so a multi-section draft pays one provider handshake per
        distinct tier, not one per prompt. The
        :class:`~creek.generate.drafts.DraftLLMResponse` return lets the
        generator detect a ``max_tokens`` truncation via the provider's stop
        reason instead of saving a silently cut-off essay.
    """
    from creek.classify.llm import LLMClassifier
    from creek.classify.llm.router import IntimateRoutingError
    from creek.generate.drafts import DEFAULT_DRAFT_MAX_TOKENS, DraftLLMResponse

    # The explicit flag wins; otherwise honour the config default. Both
    # the provider settings and this ceiling come from the same loaded
    # config so they cannot diverge.
    effective_max_tokens = (
        max_tokens
        if max_tokens is not None
        else config.draft.max_tokens or DEFAULT_DRAFT_MAX_TOKENS
    )
    clients: dict[PrivacyTier, DraftLLM] = {}

    def _client_for(tier: PrivacyTier) -> DraftLLM:
        """Return the draft client this *tier* may be sent to."""
        cached = clients.get(tier)
        if cached is not None:
            return cached
        try:
            # A draft is generation: ``classification`` names the labelling model.
            resolved = config.model_router.resolve("generation", tier)
        except IntimateRoutingError as exc:
            # The one refusal that must be legible, exactly as on ``creek
            # compile`` (#962): keying the call by tier *introduces* this
            # failure mode (all-cloud config + intimate sources), and a stack
            # trace would read as a crash rather than as the privacy
            # guarantee doing its job.
            console.print(f"[red]{exc}[/red]")
            raise typer.Exit(code=1) from exc
        classifier = LLMClassifier(resolved)
        if not classifier.available:
            console.print(
                "[red]LLM provider unavailable; cannot generate draft. "
                "Check Ollama or ANTHROPIC_API_KEY configuration.[/red]",
            )
            raise typer.Exit(code=1)

        def _invoke(prompt: str) -> DraftLLMResponse:
            """Send *prompt* to the tier-routed provider."""
            completion = classifier.invoke_prompt_with_metadata(
                prompt,
                max_tokens=effective_max_tokens,
            )
            return DraftLLMResponse(
                text=completion.text,
                stop_reason=completion.stop_reason,
            )

        clients[tier] = _invoke
        return _invoke

    return _client_for


def _run_seeded_draft(
    generator: DraftGenerator,
    *,
    seed_spec: SeedSpec,
    vault_path: Path,
    current_phase: Phase,
    override: PrivacyTierOverride | None,
) -> None:
    """Run the seeded-draft pipeline and surface errors as typer exits.

    Extracted from :func:`draft` so the CLI command body stays under
    the cyclomatic-complexity floor. The branches it owns are the
    expected error surfaces (``SeedResolutionError``,
    ``PluralitySourceError``, and a ``RuntimeError`` from an empty LLM
    body) plus the happy-path save / audit.
    """
    from creek.generate.drafts import SeedResolutionError
    from creek.generate.twist import PluralitySourceError

    try:
        draft_obj = generator.generate_seeded_draft(
            seed_spec,
            vault_path=vault_path,
            current_phase=current_phase,
        )
    except typer.Exit:
        # `typer.Exit` subclasses `RuntimeError` (see
        # `click.exceptions.Exit.__mro__`), so without this the handler below
        # would swallow an exit raised *inside* the generator — the #1031
        # tier refusal is one — print `str(Exit(1))`, which is the empty
        # string, as a blank red line, and rewrite the exit code to 1.
        raise
    except (SeedResolutionError, PluralitySourceError, RuntimeError) as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=1) from exc
    _audit_privacy_override_if_needed(
        vault_path=vault_path,
        command="draft",
        override=override,
        fragment_ids=list(draft_obj.source_fragments),
    )
    saved_path = generator.save_draft(draft_obj, vault_path)
    console.print(f"[bold green]Draft saved: {saved_path}[/bold green]")


def _read_outline_input(
    seed_outline: Path | None,
    seed_outline_text: str | None,
) -> str | None:
    """Resolve the outline input from the file/inline flags (issue #354).

    Returns ``None`` when neither flag is set so the caller falls back to
    the single-topic / mining paths. Exits 2 when both flags are set
    (mutually exclusive) or when the outline file cannot be read.
    """
    if seed_outline is not None and seed_outline_text is not None:
        console.print(
            "[red]--seed-outline and --seed-outline-text are mutually "
            "exclusive; pass only one.[/red]",
        )
        raise typer.Exit(code=2)
    if seed_outline_text is not None:
        return seed_outline_text
    if seed_outline is None:
        return None
    try:
        return seed_outline.read_text(encoding="utf-8")
    except OSError as exc:
        console.print(f"[red]Could not read --seed-outline {seed_outline}: {exc}[/red]")
        raise typer.Exit(code=2) from exc


def _build_ontology_detector(vault: Path | None) -> OntologyDetector:
    """Return an :data:`OntologyDetector` bound to the vault's LLM config.

    The returned closure runs :func:`creek.classify.prompt.detect_ontology`
    against the resolved :class:`~creek.config.LLMConfig` so each outline
    section's ontology is detected with the same provider the rest of the
    pipeline uses.
    """
    from creek.classify.prompt import detect_ontology

    config = _load_config_for_vault(vault)

    def _detect(prompt: str) -> PromptOntology:
        # `PrivacyTier.PERSONAL`, stated explicitly because the router requires
        # a tier (#1948): `prompt` is only ever an `OutlineSection.seed_text`,
        # i.e. operator-supplied `--seed-outline` / `--seed-outline-text` copy —
        # the operator's own words, not a classified fragment, so the most
        # sensitive non-Intimate tier. No fragment content reaches this
        # provider. Contrast `_build_draft_llm_factory` above, which does see
        # fragment bodies and is therefore keyed by their tier (#1031).
        return detect_ontology(
            prompt,
            config.model_router.resolve("classification", PrivacyTier.PERSONAL),
        )

    return _detect


def _run_outline_draft(
    generator: DraftGenerator,
    *,
    outline_text: str,
    vault: Path | None,
    vault_path: Path,
    current_phase: Phase,
    override: PrivacyTierOverride | None,
) -> None:
    """Run the multi-section outline pipeline and surface errors as exits.

    Extracted from :func:`draft` so the command body stays under the
    cyclomatic-complexity floor. Owns the outline-parse error surface
    (exit 2, a malformed-input error) and the ``RuntimeError`` surface
    (exit 1, a runtime failure: an empty LLM body, or a section whose
    ontology detection did not run, #1401), plus the happy-path save / audit.
    """
    from creek.generate.outline import OutlineParseError

    detector = _build_ontology_detector(vault)
    try:
        outline_draft = generator.generate_outline_draft(
            outline_text,
            vault_path=vault_path,
            detect_ontology=detector,
            current_phase=current_phase,
        )
    except OutlineParseError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=2) from exc
    except typer.Exit:
        # `typer.Exit` subclasses `RuntimeError` (see
        # `click.exceptions.Exit.__mro__`), so without this the handler below
        # would swallow an exit raised *inside* the generator — the #1031
        # tier refusal is one — print `str(Exit(1))`, which is the empty
        # string, as a blank red line, and rewrite the exit code to 1.
        raise
    except RuntimeError as exc:
        console.print(f"[red]{escape(str(exc))}[/red]")
        raise typer.Exit(code=1) from exc
    fragment_ids = [
        fid for section in outline_draft.sections for fid in section.source_fragments
    ]
    _audit_privacy_override_if_needed(
        vault_path=vault_path,
        command="draft",
        override=override,
        fragment_ids=fragment_ids,
    )
    saved_path = generator.save_outline_draft(outline_draft, vault_path)
    console.print(f"[bold green]Draft saved: {saved_path}[/bold green]")


def _validate_draft_mode(
    *,
    outline_text: str | None,
    seed_spec: SeedSpec | None,
    ontology_twist: bool,
) -> None:
    """Validate the mutually-exclusive draft modes, exiting 2 on conflict.

    The outline path (issue #354) owns the whole composition, so it
    cannot be combined with the single-topic seed flags. ``--ontology-twist``
    still requires a single-topic seed because the outline path applies
    its twist composition per section automatically.
    """
    if outline_text is not None and seed_spec is not None:
        console.print(
            "[red]--seed-outline / --seed-outline-text cannot be combined "
            "with --seed-fragment / --seed-topic / --seed-frequency / "
            "--seed-phase / --seed-mode.[/red]",
        )
        raise typer.Exit(code=2)
    has_seed = outline_text is not None or seed_spec is not None
    if ontology_twist and not has_seed:
        console.print(
            "[red]--ontology-twist requires a seed (use --seed-topic, "
            "--seed-frequency, --seed-phase, or --seed-mode) or an outline "
            "(--seed-outline / --seed-outline-text).[/red]",
        )
        raise typer.Exit(code=2)


@app.command()
def draft(
    vault: Path | None = typer.Option(None, help="Obsidian vault path"),
    skills_root: Path | None = typer.Option(
        None,
        "--skills-root",
        help="Skill tree root (default <vault>/creek-skills).",
    ),
    phase: str = typer.Option(
        "unclassified",
        help=(
            "Current Archetypal Wavelength phase. Unclassified looks for ideas in "
            "the phase of your last four weeks of notes."
        ),
    ),
    index: int = typer.Option(
        0,
        "--index",
        help="Pick the Nth mined idea (0-based, in the order `creek mine` lists).",
    ),
    voice_core: Path | None = typer.Option(
        None,
        "--voice-core",
        help="Path to a voice-core text file prepended to the prompt.",
    ),
    include_tier: str | None = typer.Option(
        None,
        "--include-tier",
        help=_INCLUDE_TIER_HELP,
    ),
    bypass_compiled: bool = typer.Option(
        False,
        "--bypass-compiled",
        help=(
            "Skip the compiled layer when gathering source material. "
            "Documented escape hatch — emits a stderr warning."
        ),
    ),
    seed_fragment: str | None = typer.Option(
        None,
        "--seed-fragment",
        help=(
            "Draft a follow-up to one specific fragment ID. "
            "Mutually exclusive with --seed-topic and the dimensional filters."
        ),
    ),
    seed_topic: str | None = typer.Option(
        None,
        "--seed-topic",
        help=(
            "Free-form topic phrase. Combinable with dimensional "
            "filters to narrow source material."
        ),
    ),
    seed_frequency: str | None = typer.Option(
        None,
        "--seed-frequency",
        help=(
            "Restrict source material to fragments with the named "
            "primary frequency. Accepts F1..F10 codes or APTITUDE labels "
            "(agency, receptivity, self-love, ...)."
        ),
    ),
    seed_phase: str | None = typer.Option(
        None,
        "--seed-phase",
        help=(
            "Restrict source material to the named wavelength phase "
            "(rising, peaking, withdrawal, diminishing, bottoming_out, restoration)."
        ),
    ),
    seed_mode: str | None = typer.Option(
        None,
        "--seed-mode",
        help=(
            "Restrict source material to the named stance "
            "(inhabit, express, collaborate, integrate, absorb)."
        ),
    ),
    ontology_twist: bool = typer.Option(
        False,
        "--ontology-twist",
        help=(
            "Enable ontology-twist composition. Computes the "
            "delta between the retrieved source profile and the operator's "
            "target profile, names divergent dimensions in the prompt, and "
            "forbids verbatim paraphrase. Requires >=2 source fragments."
        ),
    ),
    seed_outline: Path | None = typer.Option(
        None,
        "--seed-outline",
        help=(
            "Path to a markdown outline file. Each header-rooted "
            "section is composed independently with its own detected ontology, "
            "then stitched together with transition-only smoothing. Mutually "
            "exclusive with --seed-outline-text."
        ),
    ),
    seed_outline_text: str | None = typer.Option(
        None,
        "--seed-outline-text",
        help=(
            "Inline markdown outline (same per-section composition "
            "as --seed-outline). Mutually exclusive with --seed-outline."
        ),
    ),
    max_tokens: int | None = typer.Option(
        None,
        "--max-tokens",
        min=1,
        help=(
            "Maximum tokens the draft LLM may generate. Raise this for longer "
            "essays. Defaults to the vault's draft.max_tokens config (or the "
            "provider default when unset). A draft cut off at this ceiling is "
            "flagged truncated in frontmatter and warned about on stderr."
        ),
    ),
    no_llm: bool = typer.Option(
        False,
        "--no-llm",
        help=(
            "Skip every model hop after composition (the --cohesion pass). "
            "The voice check always measures and reports without a model, "
            "and never rewrites the draft."
        ),
    ),
    cohesion: bool = typer.Option(
        False,
        "--cohesion",
        help=(
            "Opt in to the no-fabrication cohesion pass: after "
            "composing a single-topic draft, run an LLM pass that smooths "
            "abrupt seams with transitions. A deterministic entity-preservation "
            "guard rejects any output that introduces a new proper noun, "
            "number, or ontology term, falling back to the original body. "
            "Default off; requires the LLM, so it is skipped under --no-llm."
        ),
    ),
) -> None:
    """Draft an essay from a mined idea with the activated skill stack.

    Mines ideas, presents the chosen idea as an invitation, assembles
    the frequency/phase/mode/register skill stack, gathers source
    material, asks the LLM to generate a draft, and saves it to
    ``07-Voice/Drafts/`` with full provenance.

    Manual seeding: pass any of ``--seed-fragment``,
    ``--seed-topic``, ``--seed-frequency``, ``--seed-phase``, or
    ``--seed-mode`` to direct composition. ``--seed-fragment`` is
    mutually exclusive with the others; topic and dimensional filters
    combine freely. When any seed flag is supplied the idea miner is
    bypassed and the draft is generated from the matching fragments,
    with the seed flags recorded in the draft's frontmatter for
    reproducibility.

    Pass ``--ontology-twist`` alongside a seed flag to enable
    ontology-twist composition — the draft's source / target ontology
    profiles are recorded in frontmatter, divergent dimensions are named
    in the prompt, and the LLM is instructed to recombine across the
    corpus rather than paraphrase any single source. Requires at least
    two source fragments.

    Pass ``--seed-outline <file>`` or ``--seed-outline-text "..."`` to
    compose a multi-section essay from a markdown outline. Each
    header-rooted section is detected, retrieved, and composed
    independently with its own ontology profile, then stitched together
    with a transition-only smoothing pass. Outline mode is mutually
    exclusive with the single-topic seed flags; a header-less outline is
    rejected with a clear error.

    Pass ``--max-tokens`` to raise the draft LLM's output ceiling for
    longer essays; a draft cut off at the ceiling is flagged
    ``truncated`` in frontmatter and warned about on stderr.

    Without ``--include-tier``, a model that runs on this computer reads your
    personal notes in full, and any other model gets their titles.
    """
    from creek.generate.ai_style.fingerprint import load_fingerprint
    from creek.generate.ai_style.preamble import build_style_preamble
    from creek.generate.drafts import DraftGenerator
    from creek.generate.grounding import GroundingThresholds, default_embedding_fn
    from creek.generate.mining import IdeaMiner

    vault_path = _resolve_vault(vault)
    skills_dir = skills_root if skills_root is not None else vault_path / "creek-skills"
    current_phase = _parse_phase(phase)
    voice_text = _read_voice_core(voice_core)
    vault_config = _load_config_for_vault(vault)
    ai_style = vault_config.ai_style
    cohesion_enabled = cohesion or vault_config.draft.cohesion
    fingerprint = load_fingerprint(vault_path, ai_style)
    style_preamble = build_style_preamble(fingerprint, ai_style)
    override = _parse_include_tier(include_tier) or _own_computer_tier(vault_config)
    seed_spec = _build_seed_spec(
        seed_fragment=seed_fragment,
        seed_topic=seed_topic,
        seed_frequency=seed_frequency,
        seed_phase=seed_phase,
        seed_mode=seed_mode,
    )
    outline_text = _read_outline_input(seed_outline, seed_outline_text)
    _validate_draft_mode(
        outline_text=outline_text,
        seed_spec=seed_spec,
        ontology_twist=ontology_twist,
    )
    llm_factory = _build_draft_llm_factory(vault_config, max_tokens)
    if bypass_compiled:
        _warn_bypass_compiled("draft")

    generator = DraftGenerator(
        # A factory, not a client: only the generator knows which fragments
        # a prompt will carry, so only it can key the router by tier (#1031).
        llm_factory=llm_factory,
        skills_root=skills_dir,
        voice_core=voice_text,
        style_preamble=style_preamble,
        privacy_override=override,
        bypass_compiled=bypass_compiled,
        ontology_twist=ontology_twist,
        # FEAT-032 grounding guard. Both kwargs are required together — the
        # generator skips the guard entirely if either is missing, which is
        # exactly how it stayed dormant on this path until #1040. The model
        # loads lazily inside the factory, so an offline host pays nothing
        # here and the generator degrades with a warning when it does.
        embedding_fn=default_embedding_fn(vault_config.embeddings),
        grounding_thresholds=GroundingThresholds.from_config(vault_config.draft),
        fingerprint=fingerprint,
        ai_style_config=ai_style,
        voice_guard_no_llm=no_llm,
        cohesion=cohesion_enabled,
    )

    if outline_text is not None:
        _run_outline_draft(
            generator,
            outline_text=outline_text,
            vault=vault,
            vault_path=vault_path,
            current_phase=current_phase,
            override=override,
        )
        return

    if seed_spec is not None:
        _run_seeded_draft(
            generator,
            seed_spec=seed_spec,
            vault_path=vault_path,
            current_phase=current_phase,
            override=override,
        )
        return

    with _exit_1_when_mining_cannot_embed():
        seeds = IdeaMiner(
            similarity=_mining_similarity(vault_config),
            privacy_override=override,
            bypass_compiled=bypass_compiled,
        ).mine_all(
            vault_path,
            current_phase=current_phase,
        )
    if not seeds:
        console.print("[yellow]No idea seeds surfaced; nothing to draft.[/yellow]")
        return
    if index < 0 or index >= len(seeds):
        console.print(
            f"[red]--index {index} is out of range (0..{len(seeds) - 1}).[/red]",
        )
        raise typer.Exit(code=2)

    idea = seeds[index]
    _audit_privacy_override_if_needed(
        vault_path=vault_path,
        command="draft",
        override=override,
        fragment_ids=list(idea.source_fragments),
    )

    console.print(generator.present_idea(idea))
    draft_obj = generator.generate_draft(
        idea,
        vault_path=vault_path,
        current_phase=current_phase,
    )
    saved_path = generator.save_draft(draft_obj, vault_path)
    console.print(f"[bold green]Draft saved: {saved_path}[/bold green]")


# ---------------------------------------------------------------------------
# `creek mission` — a personal mission and values document for Reconcile
# ---------------------------------------------------------------------------

_MISSION_LIMIT_HELP = (
    "How many of your fragments to draw on: the ones closest in meaning to "
    "what you value come first (default 12, at most 40)."
)
"""``--limit`` help. ``tests/test_cli_mission.py`` pins its two numbers to
:data:`creek.generate.mission.DEFAULT_MISSION_LIMIT` and
:data:`creek.generate.mission.MAX_MISSION_LIMIT`, which the CLI cannot import at
module load without pulling in the draft stack."""

_MISSION_PASTE_HINT = (
    "[dim]Paste the title and the body below into a new document on "
    "Reconcile's Personal page. Read it through first: it is a draft in your "
    "voice, and only you can say whether it is true.[/dim]"
)


def _mission_limit(limit: int | None) -> int:
    """Return the effective ``--limit``, exiting 2 above the cap.

    Args:
        limit: The ``--limit`` flag, or ``None`` for the default.

    Returns:
        The number of sources to draw on.

    Raises:
        typer.Exit: With code 2 when *limit* is above the cap.
    """
    from creek.generate.mission import DEFAULT_MISSION_LIMIT, MAX_MISSION_LIMIT

    if limit is None:
        return DEFAULT_MISSION_LIMIT
    if limit > MAX_MISSION_LIMIT:
        console.print(f"[red]--limit is at most {MAX_MISSION_LIMIT}.[/red]")
        raise typer.Exit(code=2)
    return limit


def _select_for_mission(
    vault_path: Path,
    config: CreekConfig,
    override: PrivacyTierOverride | None,
    limit: int,
) -> MissionSelection:
    """Return the notes a mission draws on, exiting 1 when none can be ranked.

    Args:
        vault_path: Vault root.
        config: The vault's configuration, naming its embedding model.
        override: The admission ceiling from ``--include-tier``.
        limit: How many notes to keep.

    Returns:
        The chosen notes, and how many had no up-to-date embedding.

    Raises:
        typer.Exit: With code 1 when the notes cannot be compared (#2605).
    """
    from creek.generate.mission import select_mission_sources

    try:
        return select_mission_sources(
            vault_path,
            linker=EmbeddingLinker(config.embeddings),
            override=override,
            limit=limit,
        )
    except EmbeddingModelUnavailableError as exc:
        console.print(
            "[red]No mission was written, because your notes could not be "
            f"ranked: {escape(str(exc))}[/red]"
        )
        raise typer.Exit(code=1) from exc


def _print_mission(result: MissionResult) -> None:
    """Print where *result* was saved, then its title and body, ready to paste.

    The document goes through :func:`typer.echo`, not Rich, so a ``[`` in the
    owner's own words is printed as written rather than read as markup.

    Args:
        result: The saved mission.
    """
    console.print(f"[bold green]Mission saved: {escape(str(result.path))}[/bold green]")
    console.print(_MISSION_PASTE_HINT)
    typer.echo("")
    typer.echo(f"Title: {result.document.title}")
    typer.echo("")
    typer.echo(result.markdown, nl=False)


@app.command()
def mission(
    vault: Path | None = typer.Option(None, help="Obsidian vault path"),
    include_tier: str | None = typer.Option(
        None,
        "--include-tier",
        help=(
            "Privacy-tier ceiling: open, personal, intimate, or all. The "
            "default admits open fragments only, and a fragment above the "
            "ceiling is left out entirely. Elevated values are recorded in "
            "<vault>/00-Creek-Meta/audit/privacy.jsonl."
        ),
    ),
    limit: int | None = typer.Option(None, "--limit", min=1, help=_MISSION_LIMIT_HELP),
    voice_core: Path | None = typer.Option(
        None,
        "--voice-core",
        help="Path to a voice-core text file added to the prompt.",
    ),
    max_tokens: int | None = typer.Option(
        None,
        "--max-tokens",
        min=1,
        help="Maximum tokens the model may generate for the mission.",
    ),
) -> None:
    """Draft a personal mission and values document for Reconcile.

    Picks your own fragments, never another author's or an AI's, and puts
    the ones closest in meaning to what you value first, by the embeddings
    ``creek link --method embeddings`` saved. Without them it stops and saves
    nothing. It asks the generation model for
    a one-paragraph mission and three to seven values in your voice, saves
    the result to ``07-Voice/Mission/``, and prints the title and Markdown
    body ready to paste into Reconcile's Personal page.

    The draft names no person, group or place, because a mission statement
    tied to a name is the kind of record Reconcile works hardest to protect.
    The call is routed by the most sensitive fragment it carries, so an
    intimate mission stays on the local model or is refused.
    """
    from creek.classify.llm.providers import PROVIDER_CALL_FAILURES
    from creek.generate.ai_style.fingerprint import load_fingerprint
    from creek.generate.ai_style.preamble import build_style_preamble
    from creek.generate.mission import (
        MISSION_MAX_OUTPUT_TOKENS,
        MissionParseError,
        content_tier,
        generate_mission,
    )

    vault_path = _resolve_vault(vault)
    override = _parse_include_tier(include_tier)
    voice_text = _read_voice_core(voice_core)
    source_limit = _mission_limit(limit)
    vault_config = _load_config_for_vault(vault)
    selection = _select_for_mission(vault_path, vault_config, override, source_limit)
    sources = selection.sources
    if not sources:
        console.print(
            "[yellow]No fragments of your own within this tier; nothing to "
            "draft a mission from. Fragments `creek classify` has not tiered "
            "yet count as personal: pass --include-tier personal to use "
            "them.[/yellow]"
        )
        return
    _audit_privacy_override_if_needed(
        vault_path=vault_path,
        command="mission",
        override=override,
        fragment_ids=[source.fragment_id for source in sources],
    )
    if selection.unranked:
        console.print(
            f"[yellow]{selection.unranked} of your notes have no up-to-date "
            "embedding and were left out. Run `creek link --method embeddings` "
            "to include them.[/yellow]"
        )
    ai_style = vault_config.ai_style
    llm_factory = _build_draft_llm_factory(
        vault_config, max_tokens or MISSION_MAX_OUTPUT_TOKENS
    )
    try:
        result = generate_mission(
            vault_path,
            llm=llm_factory(content_tier(sources)),
            sources=sources,
            style_preamble=build_style_preamble(
                load_fingerprint(vault_path, ai_style), ai_style
            ),
            voice_core=voice_text,
        )
    except MissionParseError as exc:
        console.print(
            f"[red]The model's answer could not be read as a mission "
            f"({escape(str(exc))}). Nothing was saved; run it again.[/red]"
        )
        raise typer.Exit(code=1) from exc
    except PROVIDER_CALL_FAILURES as exc:
        console.print(
            "[red]The LLM provider failed while writing the mission "
            f"({type(exc).__name__}). Nothing was saved.[/red]"
        )
        raise typer.Exit(code=1) from exc
    _print_mission(result)


# ---------------------------------------------------------------------------
# `creek save` — answer-filing-back primitive (FEAT-009)
# ---------------------------------------------------------------------------


_SAVE_TARGET_HELP = (
    "Destination type: thread, eddy, praxis, paradox, unnamed, draft, "
    "ai-as-user, or observation. Paradox always routes to 10-Liminal/Paradoxes/ "
    "regardless of other inputs; ai-as-user files kept AI output to "
    "11-Other-Authors/ai-as-user/; observation files raw wavelength reflections "
    "to 05-Wavelength/Observations/."
)
_SAVE_TITLE_HELP = (
    "Optional title, written verbatim at every tier. Omit it and the note "
    "is titled from the body's first line at --tier open only; above open "
    "it gets a non-revealing 'untitled <target> <digest>' stand-in, because "
    "the title is also the filename (issue #1505)."
)
"""Help for ``--title``.

Spells out the tier-conditional fallback because the flag's blast radius is
not where an operator looks for it: the title is written into the note's
frontmatter in the clear, slugified into the *filename*, and — for
``ai-as-user`` — embedded in the fragment ``id``. Advertising only
"optional" is what let #1505 read as intended behaviour for two releases.
"""

_SAVE_TIER_HELP = (
    "Privacy tier (open|personal|intimate). Required on every save; "
    "creek save never infers a tier from --provenance."
)
_SAVE_TIER_REQUIRED_MSG = (
    "--tier is required. Pass --tier open|personal|intimate explicitly; "
    "creek save never infers a tier from --provenance."
)
"""Refusal text when ``--tier`` is omitted for a file-sourced body."""
_SAVE_TIER_REQUIRED_STDIN_MSG = (
    "--tier is required when the body comes from stdin. "
    "Pass --tier open|personal|intimate explicitly."
)
"""Refusal text when ``--tier`` is omitted and the body arrived on stdin.

Distinct from :data:`_SAVE_TIER_REQUIRED_MSG` because the stdin shape has
no ``--body`` path for the operator to look at: naming stdin tells them
which half of the invocation the missing flag belongs to.
"""
_SAVE_SOURCE_KINDS: tuple[str, ...] = (
    "discord",
    "claude-session",
    "manual",
    "mcp",
)
"""Allowed ``--source-kind`` values; mirrors the ``saved_from`` schema.

Validated at the CLI boundary (rather than typing :class:`SaveRequest`
as a ``Literal``) so the CLI exits 2 with a clear error listing the
accepted values, consistent with how ``--target`` and ``--tier`` are
parsed. A stricter type on the dataclass would silently accept any
string at the library boundary, which is exactly what the reviewer
flagged before the MCP surface (FEAT-016) goes live."""


def _parse_save_source_kind(value: str) -> str:
    """Validate ``--source-kind`` or exit 2 with a clear listing."""
    if value in _SAVE_SOURCE_KINDS:
        return value
    options = ", ".join(_SAVE_SOURCE_KINDS)
    console.print(
        f"[red]Unknown --source-kind {value!r}. Supported: {options}.[/red]",
    )
    raise typer.Exit(code=2)


def _read_save_body(body_arg: str | None) -> tuple[str, bool]:
    """Return ``(body_text, came_from_stdin)`` for the ``--body`` option.

    ``--body`` accepts a path or ``-`` (explicit stdin); omitting it
    also reads from stdin. A non-existent path is a hard error rather
    than a silent inline fallback — for a privacy-sensitive filing
    tool, filing the path string itself when the operator mistyped a
    file path is dangerously confusing (the resulting note's body is
    the path, and the operator believes their answer was filed).
    """
    if body_arg is None or body_arg == "-":
        return sys.stdin.read(), True
    body_path = Path(body_arg)
    if not body_path.exists():
        console.print(
            f"[red]--body path does not exist: {body_arg}. "
            "Pass '-' (or omit --body) to read the body from stdin.[/red]",
        )
        raise typer.Exit(code=2)
    return body_path.read_text(encoding="utf-8"), False


def _parse_save_target(value: str) -> SaveTarget:
    """Parse the ``--target`` value or exit 2 with a clear listing."""
    try:
        return SaveTarget(value)
    except ValueError as exc:
        options = ", ".join(member.value for member in SaveTarget)
        console.print(
            f"[red]Unknown --target {value!r}. Supported: {options}.[/red]",
        )
        raise typer.Exit(code=2) from exc


def _parse_save_tier(value: str | None) -> PrivacyTier | None:
    """Parse ``--tier`` into a :class:`PrivacyTier`, or ``None`` if unset."""
    if value is None:
        return None
    try:
        return PrivacyTier(value)
    except ValueError as exc:
        options = ", ".join(
            member.value for member in PrivacyTier if member != PrivacyTier.UNCLASSIFIED
        )
        console.print(
            f"[red]Unknown --tier {value!r}. Supported: {options}.[/red]",
        )
        raise typer.Exit(code=2) from exc


def _resolve_save_tier(
    tier: PrivacyTier | None,
    *,
    came_from_stdin: bool,
) -> PrivacyTier:
    """Return the operator's explicit tier, or refuse the save (issue #1434).

    The tier is always explicit. There is no default and no inheritance:
    ``creek save`` never derives a tier from ``--provenance`` or from the
    source fragments, because only the caller knows what the body it is
    filing was actually derived from. Omitting ``--tier`` is a refusal,
    not a hint. Previously an omitted ``--tier`` resolved to ``open``
    whenever ``--provenance`` was supplied, which filed content derived
    from an ``intimate`` fragment in the clear.

    Args:
        tier: The parsed ``--tier`` value, or ``None`` when it was omitted.
        came_from_stdin: Whether the body arrived on stdin. Selects the
            wording of the refusal so the message matches the invocation
            the operator actually typed.

    Returns:
        The tier the note must be filed at.

    Raises:
        typer.Exit: With code 2 when ``--tier`` was omitted.
    """
    if tier is not None:
        return tier
    message = (
        _SAVE_TIER_REQUIRED_STDIN_MSG if came_from_stdin else _SAVE_TIER_REQUIRED_MSG
    )
    console.print(f"[red]{message}[/red]")
    raise typer.Exit(code=2)


author_llm_factory: VoiceClientFactory | None = None
"""Injection seam for the ``author`` command's voice client (#1254).

The CLI twin of ``build_server(author_llm_factory=...)``, and it exists for
the same reason: ``creek author`` otherwise builds its voice client from the
vault's own config, so on a host with no provider it prints "rendering the
deterministic stub", exits ``0`` and writes nothing — and *no hermetic test
could tell that apart from a live run*, because a Typer command has no
argument through which a Python callable can be handed in. That gap is why
#1027's wiring contract could only record #460/#649/#658 as an exemption
instead of asserting against it.

A module attribute rather than a parameter because the seam has to survive
``CliRunner.invoke(app, argv)``, which passes strings and nothing else;
``tests/test_wiring_contract.py`` patches it for the length of one run.
``None`` — the production value, never assigned anywhere in ``creek/`` — keeps
the config-built factory, so the shipped behaviour is byte-identical.
"""


def _validate_author_inputs(
    medium: str, query: str | None, work: Path | None, supported: frozenset[str]
) -> None:
    """Validate the ``author`` command's medium/query/work combination.

    Enforces the per-medium input contract: a known medium, ``--work`` required
    for ``book-report``, and ``--query`` required for every other medium.

    Args:
        medium: The requested output medium.
        query: The optional ``--query`` value.
        work: The optional ``--work`` path (book-report only).
        supported: The set of wired mediums.

    Raises:
        typer.Exit: With code 2 when the combination is invalid.
    """
    if medium not in supported:
        wired = ", ".join(repr(m) for m in sorted(supported))
        console.print(
            f"[red]Unsupported --medium {medium!r}; available mediums are "
            f"{wired}.[/red]",
        )
        raise typer.Exit(code=2)
    if medium == "book-report" and work is None:
        console.print(
            "[red]--work is required for --medium book-report: pass the "
            "11-Other-Authors/<author>/<work> path to report on.[/red]",
        )
        raise typer.Exit(code=2)
    if medium != "book-report" and query is None:
        console.print(
            f"[red]--query is required for --medium {medium}.[/red]",
        )
        raise typer.Exit(code=2)


def _compose_author_query(query: str | None, work: Path | None) -> str:
    """Compose the effective query string the conductor receives.

    For ``book-report`` the query is derived from the ``--work`` path (so
    ``--work`` is a CLI-layer convenience and the conductor signature is
    unchanged), with any explicit ``--query`` appended. Otherwise the validated
    ``--query`` is used verbatim.

    Args:
        query: The optional ``--query`` value.
        work: The optional ``--work`` path (book-report only).

    Returns:
        The effective query string to author from.

    Raises:
        ValueError: If both ``query`` and ``work`` are ``None`` — the
            upstream-validated invariant has been violated.
    """
    if work is not None:
        derived = f"Report on the work at {work}, relating it to my threads and eddies."
        return f"{derived} {query}" if query else derived
    if query is None:
        # Unreachable via the CLI: ``_validate_author_inputs`` requires a query
        # for every non-book-report medium, and book-report always supplies
        # ``--work`` (handled above). Make that contract explicit instead of
        # silently authoring from an empty query.
        msg = "--query or --work must be provided to compose an author query."
        raise ValueError(msg)
    return query


_PRIVACY_DIMENSION = "privacy_compliance"
"""The reflection dimension whose findings make ``creek author`` withhold a body.

Named once because it is asserted on twice — to select the findings and to name
the gate in the refusal — and because the refusal is only intelligible if the
word the operator reads is the same one the reflection node emitted (#1310).
"""


def _preflight_medium_contract(medium: str, vault_path: Path) -> None:
    """Refuse to author when *medium*'s contract cannot be loaded (#1310).

    The contract carries the ``default_privacy_tier`` that the HARD privacy gate
    measures a draft against, and a vault may shadow a shipped contract with a
    malformed one at ``00-Creek-Meta/Skills/mediums/<medium>.MEDIUM.md``. An
    unusable contract therefore means *no ceiling*, which is the whole defect
    #1310 closes — so it fails closed here, before anything is drafted or
    printed, rather than degrading to a contract-less run.

    The contract is loaded a second time inside
    :func:`creek.author.conductor.run_author`; re-reading one small skill file
    is cheaper than widening that function's signature to accept a pre-loaded
    contract, and it keeps a single loader as the source of truth. That loader
    runs :func:`creek.author.contracts.assert_contract_conformant` too, so an
    empty ``structure`` or weights that do not sum to 1 are refused here (#1464).

    Args:
        medium: The requested output medium (already validated as supported).
        vault_path: The resolved vault root to load the contract from.

    Raises:
        typer.Exit: With code 1 when the contract cannot be read, parsed, or
            validated.
    """
    # Function-local, matching this module's style for heavyweight/optional
    # imports. ``ValidationError`` is not a ``ValueError`` in Pydantic v2 and
    # ``yaml.YAMLError`` is not one either, so both are named explicitly
    # alongside ``OSError`` (unreadable file) and ``ValueError``
    # (``ContractConformanceError`` and friends).
    import yaml
    from pydantic import ValidationError

    from creek.author.contracts import (
        ContractConformanceError,
        load_medium_contract,
    )

    try:
        load_medium_contract(medium, vault_path)
    except ContractConformanceError as exc:
        # Its message is Creek's own list of the broken rules, so it can be
        # shown; escaped because the keys it names come from the file.
        console.print(
            f"[red]Refusing to author: {escape(str(exc))}. Fix or remove "
            f"00-Creek-Meta/Skills/mediums/{medium}.MEDIUM.md.[/red]",
        )
        raise typer.Exit(code=1) from exc
    except (OSError, ValueError, ValidationError, yaml.YAMLError) as exc:
        # The exception *class* only: a pydantic/YAML message embeds the
        # offending input, and Rich would try to read its square brackets as
        # markup. The path below is what the operator actually needs to fix.
        console.print(
            f"[red]Refusing to author: the {medium!r} medium contract could not "
            f"be loaded ({type(exc).__name__}). That contract declares the "
            "privacy ceiling the draft is judged against, so authoring without "
            "it is refused. Fix or remove "
            f"00-Creek-Meta/Skills/mediums/{medium}.MEDIUM.md.[/red]",
        )
        raise typer.Exit(code=1) from exc


def report_author_voice(
    vault: Path, draft: AuthoredDraft, *, console: Console = console
) -> None:
    """Print and log the finished desk draft's end-state voice rating.

    The AI-style tells are report-only measurements (#2162): the rating is
    printed beside the verdict and appended to the vault's voice-ratings
    ledger, and nothing about the draft depends on it. The line carries only
    numbers and closed feature keys, never prose. With no fingerprint that can
    judge (none built, too thin, or the subsystem off) it says the voice was
    not measured, so silence is never read as "in voice".

    Args:
        vault: The vault whose fingerprint rates the draft.
        draft: The desk's finished draft.
        console: Where the line is printed.
    """
    from creek.generate.ai_style.rating import load_voice_scorer, record_voice_rating

    scorer = load_voice_scorer(vault)
    rating = None if scorer is None else scorer.rate(draft.body)
    record_voice_rating(
        vault, tool="creek author", rating=rating, attempts=max(draft.rounds, 1)
    )
    if rating is None:
        console.print(
            "voice: not measured — no voice fingerprint thick enough to rate "
            "against; run `creek report --type fingerprint` to build one",
            markup=False,
        )
        return
    where = "in your usual voice" if rating.in_voice else "off your usual voice"
    diverging = ", ".join(rating.diverging) or "none"
    console.print(
        f"voice: {where} — distance {rating.voice_distance:.2f} against the "
        f"{rating.voice_distance_upper:.2f} ceiling; diverging: {diverging} "
        "(reported only, never used to judge the draft)",
        markup=False,
    )


def _emit_author_result(draft: AuthoredDraft) -> None:
    """Print the run summary, then either the draft body or a privacy refusal.

    The summary line is unconditional — an operator is told the verdict either
    way — but the body is withheld whenever the reflection node raised a
    :data:`_PRIVACY_DIMENSION` finding, because that finding *means* the body
    reproduces text above the medium's privacy ceiling (#1310).

    The trigger is that one dimension, never ``ESCALATE`` as such: escalation is
    routine on this surface (an empty vault escalates, and any unresolved soft
    finding escalates once the round budget runs out), so refusing on it would
    withhold ordinary drafts. Each finding's message is echoed because it names
    the offending fragment id and tier — and only those, never the protected
    text itself.

    Args:
        draft: The finished draft returned by
            :func:`creek.author.conductor.run_author`.

    Raises:
        typer.Exit: With code 1 when the draft carries any privacy finding.
    """
    console.print(
        f"medium={draft.medium} verdict={draft.verdict} "
        f"rounds={draft.rounds} provenance={len(draft.provenance)}",
    )
    # #1261: `provenance=0` above is technically a signal and practically not
    # one -- it names a count, not a cause, and the only other hint was a
    # lowercase `(no grounded evidence)` fallback inside the body. Say plainly
    # what happened and what to do about it. The filter is unchanged: #1079
    # settled that a missing tier resolves restrictively.
    if has_zero_evidence(draft):
        console.print(f"[yellow]{ZERO_EVIDENCE_WARNING}[/yellow]")
    # #2250: a check the desk could not judge (no model for it) is said
    # plainly; it neither failed nor passed the draft.
    for warning in unjudged_warnings(draft):
        console.print(f"[yellow]{escape(warning)}[/yellow]")
    leaks = [hit for hit in draft.findings if hit.dimension == _PRIVACY_DIMENSION]
    if not leaks:
        console.print(draft.body)
        return
    # ``escape`` because each message interpolates a fragment id read straight
    # from the vault: an id carrying square brackets is otherwise parsed as Rich
    # markup, which either silently renders the WRONG id (``frag[bold]x`` prints
    # as ``fragx``) or raises ``MarkupError`` and replaces the refusal with a
    # traceback. A HARD gate's refusal has to survive its own input (#1310).
    detail = escape(" ".join(hit.message for hit in leaks))
    console.print(
        f"[red]Draft withheld: {len(leaks)} privacy problem(s) found, so the "
        f"body is not printed. {detail} Narrow --include-tier, or redact the "
        "cited fragments, then re-run.[/red]",
    )
    raise typer.Exit(code=1)


@app.command()
def author(
    query: str | None = typer.Option(None, "--query", help="What to author about."),
    medium: str = typer.Option(
        "research",
        "--medium",
        help=(
            "Output medium: research, chat, essay, research-piece, "
            "book-report, or how-to."
        ),
    ),
    work: Path | None = typer.Option(
        None,
        "--work",
        exists=True,
        file_okay=False,
        dir_okay=True,
        help="For book-report: the 11-Other-Authors/<author>/<work> path to report on.",
    ),
    vault: Path | None = typer.Option(None, help="Obsidian vault path"),
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        help=(
            "Print the pipeline plan and the gathered evidence summary, "
            "without voicing or reflection."
        ),
    ),
    max_rounds: int | None = typer.Option(
        None,
        "--max-rounds",
        min=1,
        max=10,
        help=(
            "Override the Conductor's voice/reflect round bound. Defaults to "
            "the vault's author.max_author_rounds config (3)."
        ),
    ),
    include_tier: str | None = typer.Option(
        None,
        "--include-tier",
        help=(
            "Privacy ceiling for retrieved evidence: open (default) / personal "
            "/ intimate / all. Fragments above the ceiling are excluded from "
            "the desk's evidence (#660)."
        ),
    ),
) -> None:
    """Author a piece with the Creek Writing Desk.

    Drives an end-to-end author desk. The Graph, Retrieval, and Ontology
    specialists and the Reflection node do **real, deterministic** work — a
    link-graph walk, embedding-based retrieval, rule-based ontology grounding,
    and quality-gate judging. The Voice node renders **live via the configured
    ``generation`` provider** when one is available (routed by content tier so
    Intimate stays local, #661), and falls back to a deterministic rendering when
    no provider is configured/available. Returns a shaped
    :class:`~creek.author.models.AuthoredDraft`. ``--dry-run`` plans and gathers
    real evidence only (no voicing or reflection). ``book-report`` takes
    ``--work`` (the 11-Other-Authors path) instead of ``--query``; every other
    medium requires ``--query``.

    The run is judged against the medium's contract. If that contract cannot be
    loaded, or if the finished draft reproduces text above the contract's
    privacy tier, the command prints the verdict, refuses, and exits non-zero
    **without printing the body**. A ``chat`` draft is truncated to the medium's
    character ceiling.
    """
    from creek.author import SUPPORTED_MEDIUMS, build_default_conductor, run_author
    from creek.author.client import AuthorLLMClient

    _validate_author_inputs(medium, query, work, SUPPORTED_MEDIUMS)
    effective_query = _compose_author_query(query, work)

    config = _load_config_for_vault(vault)
    vault_path = _resolve_vault(vault if vault is not None else config.vault_path)
    rounds = max_rounds if max_rounds is not None else config.author.max_author_rounds
    # #660: the privacy ceiling for retrieved evidence (default OPEN).
    override = _parse_include_tier(include_tier)

    if dry_run:
        # The dry run only plans + gathers evidence; no voicing, so no client.
        # Deliberately still the contract-less ``build_default_conductor``
        # rather than ``plan_author`` (#1310): this branch renders no body, so
        # there is nothing for the privacy gate to gate, and ``plan_author``
        # returns counts only — switching to it would silently drop the
        # ``_audit_privacy_override_if_needed`` call below, losing the record
        # that the operator accessed elevated content, for zero privacy gain.
        conductor = build_default_conductor(max_rounds=rounds)
        evidence = conductor.gather_evidence(
            effective_query,
            vault_path,
            override=override,
        )
        # #660: an elevated --include-tier admits above-OPEN fragments into the
        # evidence; record that operator decision in the privacy audit (no-op
        # for None/OPEN). Mirrors the other --include-tier callers.
        _audit_privacy_override_if_needed(
            vault_path=vault_path,
            command="author",
            override=override,
            fragment_ids=evidence.all_source_fragments(),
        )
        console.print(f"PLAN: {' → '.join(conductor.plan())}")
        console.print(
            f"EVIDENCE: {len(evidence.claims)} claims, "
            f"{len(evidence.all_source_fragments())} source_fragments",
        )
        return

    # #1310: fail closed on an unusable contract *before* anything is printed —
    # a run with no ceiling is exactly the leak this command must not ship.
    _preflight_medium_contract(medium, vault_path)

    # #658/#661: build the router-resolved voice client *per the run's content
    # tier* so live voicing of Intimate content is redirected to a local
    # provider by the chokepoint. The factory falls back to ``None``
    # (deterministic stub) when the provider is unavailable.
    def _config_voice_client(tier: PrivacyTier | None) -> AuthorLLMClient | None:
        return AuthorLLMClient.for_voice_or_none(
            config.model_router,
            author=config.author,
            tier=tier,
        )

    # #1254: an injected factory wins, which is the only way a test can reach
    # past the desk. Production never assigns it, so this reads as the config
    # factory on every real run.
    _voice_client = author_llm_factory or _config_voice_client

    if _voice_client(None) is None:
        console.print(
            "[dim]No LLM provider available — rendering the deterministic "
            "stub. Configure llm.generation (and consent for a cloud provider) "
            "for live voicing.[/dim]",
        )
    # #1310: route through ``run_author`` rather than driving a conductor
    # directly, so the run carries the medium contract (the privacy ceiling the
    # HARD gate needs) and the chat character ceiling, both of which
    # ``Conductor.run`` alone does not apply. #1465: ``max_rounds`` stays
    # explicit because ``config`` above resolves from the RAW ``--vault`` flag
    # while ``vault_path`` falls back to ``config.vault_path`` when the flag is
    # omitted — two different roots. Dropping the argument would silently start
    # sourcing the budget from a different file than the one already read here.
    draft_result = run_author(
        medium=medium,
        query=effective_query,
        vault=vault_path,
        max_rounds=rounds,
        voice_client_factory=_voice_client,
        override=override,
    )
    # #660: audit the elevated access using the fragments actually cited in the
    # draft's provenance (no-op for None/OPEN). Before any refusal on purpose —
    # the operator did read elevated content, and withholding the draft does not
    # un-read it, so the audit trail must record the access either way (#1310).
    _audit_privacy_override_if_needed(
        vault_path=vault_path,
        command="author",
        override=override,
        fragment_ids=[
            fid for entry in draft_result.provenance for fid in entry.fragment_ids
        ],
    )
    report_author_voice(vault_path, draft_result)
    _emit_author_result(draft_result)


@app.command(name="save")
def save_cmd(
    target: str = typer.Option(
        ...,
        "--target",
        help=_SAVE_TARGET_HELP,
    ),
    body: str | None = typer.Option(
        None,
        "--body",
        help="Path to the body file, '-' for stdin, or omitted for stdin.",
    ),
    title: str | None = typer.Option(
        None,
        "--title",
        help=_SAVE_TITLE_HELP,
    ),
    provenance: str | None = typer.Option(
        None,
        "--provenance",
        help="Comma-separated contributing fragment IDs (e.g. frag-001,frag-002).",
    ),
    source: str | None = typer.Option(
        None,
        "--source",
        help="Opaque source ID (conversation/discord-msg/claude-session).",
    ),
    source_kind: str = typer.Option(
        "manual",
        "--source-kind",
        help="Source kind: discord, claude-session, manual, or mcp.",
    ),
    tier: str | None = typer.Option(None, "--tier", help=_SAVE_TIER_HELP),
    full_body: bool = typer.Option(
        False,
        "--full-body",
        help="Allow personal/unclassified bodies into the vault unredacted.",
    ),
    vault: Path | None = typer.Option(None, help="Obsidian vault path"),
) -> None:
    """File an answer back into the vault.

    Writes a properly-classified note with full ``saved_from``
    frontmatter to the directory chosen by ``--target``. Honours
    privacy-tier policy: intimate bodies are diverted to the
    gitignored ``10-Liminal/Compost/intimate-stubs/`` directory and
    only a title-only summary is written into the vault; personal
    and unclassified bodies (which rank together, #876/#961) are
    summarised unless ``--full-body`` is passed; paradox
    saves always land in ``10-Liminal/Paradoxes/`` and, since #1491,
    honour ``--tier`` there exactly like every other target.

    ``--title`` is optional but not free above ``open``. The title is
    written in the clear, slugified into the filename, and (for
    ``ai-as-user``) embedded in the fragment ``id``, so since #1505 an
    omitted ``--title`` falls back to the body's first line only at
    ``open``; above it the note is titled ``untitled <target>
    <digest>``. ``--full-body`` does not relax that — it widens the
    body, not the filename. Pass ``--title`` to name a private note.
    """
    from creek.save import SaveRequest, save_to_vault

    save_target = _parse_save_target(target)
    parsed_source_kind = _parse_save_source_kind(source_kind)
    body_text, came_from_stdin = _read_save_body(body)
    parsed_tier = _parse_save_tier(tier)
    fragments = tuple(
        frag.strip() for frag in (provenance or "").split(",") if frag.strip()
    )
    effective_tier = _resolve_save_tier(
        parsed_tier,
        came_from_stdin=came_from_stdin,
    )
    vault_path = _resolve_vault(vault)
    request = SaveRequest(
        target=save_target,
        body=body_text,
        title=title,
        tier=effective_tier,
        provenance=fragments,
        source_kind=parsed_source_kind,
        source_id=source,
        saved_by=_operator_identity(),
        full_body=full_body,
    )
    written = save_to_vault(request, vault_path=vault_path)
    console.print(f"[bold green]Saved {save_target.value} -> {written}[/bold green]")


# ---------------------------------------------------------------------------
# Clean subcommands
# ---------------------------------------------------------------------------


def _load_config_for_vault(
    vault: Path | None,
    *,
    warn_on_missing: bool = True,
) -> CreekConfig:
    """Load :class:`CreekConfig`, auto-discovering ``--vault``'s config (issue #322).

    The CLI's adapter over :func:`creek.config.load_vault_config`, which
    #1409 made the single spelling of "resolve this vault's config". Every
    command that accepts ``--vault <path>`` automatically picks up
    ``<path>/00-Creek-Meta/creek_config.yaml`` when neither ``--config`` nor
    ``CREEK_CONFIG`` is set. Explicit overrides still take precedence; the
    helper is otherwise transparent to its callers.

    It survives the convergence rather than being replaced at all thirty-odd
    call sites because it flips the shared resolver's ``warn_on_missing``
    default to ``True``: the CLI has an operator console to warn at, and most
    of the resolver's other callers (MCP tools, the Writing Desk's agents) do
    not.

    Args:
        vault: Vault root from the command's ``--vault`` flag, or
            ``None`` when the command was invoked without one.
        warn_on_missing: Whether a missing config file logs the multi-line
            "running with built-in defaults" warning. The ``report`` command
            already resolved and warned once before dispatch, so its
            per-handler re-resolutions (#1313) pass ``False`` rather than
            repeat the same warning two or three times in one invocation.

    Returns:
        A fully-validated :class:`CreekConfig`.
    """
    return load_vault_config(vault, warn_on_missing=warn_on_missing)


def _resolve_vault(vault: Path | None) -> Path:
    """Resolve vault path from argument or config.

    Args:
        vault: Explicit vault path, or None to use config default.

    Returns:
        Resolved vault path.
    """
    if vault is not None:
        return vault
    return _load_config_for_vault(vault).vault_path


@clean_app.command(name="orphans")
def clean_orphans(
    vault: Path | None = typer.Option(None, help="Obsidian vault path"),
    age_days: int = typer.Option(30, help="Minimum age in days for orphan detection"),
) -> None:
    """Identify fragments with zero incoming/outgoing links after N days."""
    from creek.clean.hygiene import OrphanScanner

    vault_path = _resolve_vault(vault)
    result = OrphanScanner(age_days=age_days).scan(vault_path)

    console.print("\n[bold]Orphan Scan[/bold]")
    console.print(f"Total fragments: {result.total_fragments}")
    console.print(f"Orphans found: {len(result.orphan_paths)}")

    if result.orphan_paths:
        table = Table(title="Orphaned Fragments")
        table.add_column("Path", style="dim")
        for path in result.orphan_paths:
            table.add_row(path)
        console.print(table)


@clean_app.command(name="stale-reviews")
def clean_stale_reviews(
    vault: Path | None = typer.Option(None, help="Obsidian vault path"),
    age_days: int = typer.Option(14, help="Maximum age in days for review items"),
) -> None:
    """Find review queue items older than N days."""
    from creek.clean.hygiene import StaleReviewScanner

    vault_path = _resolve_vault(vault)
    result = StaleReviewScanner(age_days=age_days).scan(vault_path)

    console.print("\n[bold]Stale Review Scan[/bold]")
    console.print(f"Total review files: {result.total_review_files}")
    console.print(f"Stale files: {len(result.stale_paths)}")

    if result.stale_paths:
        table = Table(title="Stale Review Files")
        table.add_column("Path", style="dim")
        for path in result.stale_paths:
            table.add_row(path)
        console.print(table)


@clean_app.command(name="broken-links")
def clean_broken_links(
    vault: Path | None = typer.Option(None, help="Obsidian vault path"),
) -> None:
    """Scan the vault for wiki-links pointing to nonexistent files.

    Surveys every markdown file except Creek's own report folders
    (``00-Creek-Meta/Processing-Log/``, ``State/``, ``Ontology/``), which
    quote findings back and would inflate the count on each rerun.
    """
    from creek.clean.hygiene import BrokenLinkScanner

    vault_path = _resolve_vault(vault)
    result = BrokenLinkScanner().scan(vault_path)

    console.print("\n[bold]Broken Link Scan[/bold]")
    console.print(f"Files scanned: {result.total_files_scanned}")
    console.print(f"Broken links: {result.total_broken}")

    if result.broken_links:
        table = Table(title="Broken Links")
        table.add_column("Source File", style="dim")
        table.add_column("Broken Target")
        for source_file, targets in result.broken_links.items():
            for target in targets:
                table.add_row(source_file, escape(target))
        console.print(table)


@clean_app.command(name="duplicates")
def clean_duplicates(
    vault: Path | None = typer.Option(None, help="Obsidian vault path"),
) -> None:
    """Execute normalized dedup sweep and output review report."""
    from creek.clean.hygiene import DuplicateScanner

    vault_path = _resolve_vault(vault)
    result = DuplicateScanner().scan(vault_path)

    console.print("\n[bold]Duplicate Scan[/bold]")
    console.print(f"Total fragments: {result.total_fragments}")
    console.print(f"Duplicate candidates: {len(result.candidates)}")

    if result.candidates:
        table = Table(title="Duplicate Candidates")
        table.add_column("File A", style="dim")
        table.add_column("File B", style="dim")
        table.add_column("Match Type")
        for candidate in result.candidates:
            table.add_row(candidate.file_a, candidate.file_b, candidate.match_type)
        console.print(table)


@clean_app.command(name="report")
def clean_report(
    vault: Path | None = typer.Option(None, help="Obsidian vault path"),
    output: Path | None = typer.Option(None, help="Output markdown report path"),
) -> None:
    """Provide summary statistics on vault health."""
    from creek.clean.hygiene import HygieneReporter

    vault_path = _resolve_vault(vault)
    reporter = HygieneReporter()
    hygiene_report = reporter.generate(vault_path)

    table = Table(title="Vault Health Summary")
    table.add_column("Metric", style="bold")
    table.add_column("Count", justify="right")
    table.add_row("Total fragments", str(hygiene_report.total_fragments))
    table.add_row("Orphaned fragments", str(hygiene_report.orphan_count))
    table.add_row("Stale review files", str(hygiene_report.stale_review_count))
    table.add_row("Broken links", str(hygiene_report.broken_link_count))
    table.add_row("Duplicate candidates", str(hygiene_report.duplicate_candidate_count))
    console.print(table)

    if output is not None:
        reporter.write_markdown(hygiene_report, output)
        console.print(f"\n[green]Report written to {output}[/green]")


# ---------------------------------------------------------------------------
# Purge subcommands
# ---------------------------------------------------------------------------


_MAX_DELETED_FILE_ROWS = 20
"""How many deleted paths the purge summary table prints before capping.

A vault purge used to report the three top-level folders it walked, so
an unbounded table was three rows. Since #1340 it reports one row per
destroyed fragment, which at vault scale is a scrollback flood that
pushes the counts — the part an operator actually reads — off screen.
Twenty is enough to recognise *what kind* of content was destroyed
without becoming the output. The remainder is always stated, never
silently dropped: a truncated erasure record that does not admit it is
truncated is worse than a long one, and ``PurgeAuditEntry`` does not
carry ``deleted_files``, so there is no log to defer the operator to.
"""


def _render_embeddings_purge_shortfall(result: PurgeResult) -> None:
    """Say so, on screen, when the embeddings cache outlived the erasure.

    The sibling shortfall — an undecodable body — already prints here, and an
    erasure that fell short must say so where the operator is already looking.
    Without this the only signals are a WARNING log line and the audit JSONL,
    neither of which an operator running ``creek purge vault`` interactively
    is reading, so a partial erasure would look complete on screen.

    The cache matters specifically because its vectors are partially
    invertible back to the purged content, so a surviving cache is a surviving
    derivative, not merely untidy.

    Args:
        result: The completed purge result.
    """
    if not result.embeddings_cache_undeleted:
        return
    console.print(
        "[red]The embeddings cache could not be deleted, so this erasure is "
        "PARTIAL.[/red] It may still hold vectors derived from the purged "
        "content. Remove "
        "[bold]00-Creek-Meta/embeddings.parquet[/bold] by hand, then re-run "
        "[bold]creek purge vault[/bold] to confirm."
    )


def _render_voice_purge_notes(result: PurgeResult) -> None:
    """Render the ``07-Voice`` sweep's count, follow-up, and any shortfall.

    Two things an operator cannot infer from the count alone. First, the
    swept notes are *shared* derived artifacts: deleting the profile or
    glossary that quoted the purged fragment also drops every other
    fragment's legitimately-retained content from it until the report is
    regenerated, so the follow-up command is named here rather than left
    to be discovered. Second, a fragment whose body is not valid UTF-8
    cannot be matched against a profile at all (#1211), and an erasure
    that fell short must say so where the operator is already looking —
    the audit ``outcome`` line records the same shortfall as
    ``status="partial"``.

    Args:
        result: The completed purge result.
    """
    if result.voice_artifacts_removed:
        console.print(
            f"Voice artifacts removed: {result.voice_artifacts_removed}",
        )
        console.print(
            "[dim]Those derived notes are shared: re-run "
            "`creek report --type voice` and `creek report --type lexicon` "
            "to regenerate them for the fragments that remain.[/dim]",
        )
    if result.voice_body_undecodable:
        named = ", ".join(result.voice_body_undecodable)
        console.print(
            f"[red]Voice sweep INCOMPLETE for: {named}[/red] — "
            "the body is not valid UTF-8, so a "
            "07-Voice/<register>-profile.md may still quote it. "
            "Re-run `creek report --type voice` to regenerate 07-Voice.",
        )


def _render_report_mentions(result: PurgeResult, vault_path: Path) -> None:
    """Say where the reports the owner keeps still name an erased note (#2631).

    One line per report, unwrapped, so the command on it can be copied.

    Args:
        result: The completed purge result.
        vault_path: The vault it ran on, for the command.
    """
    erased = "the notes this would erase" if result.dry_run else "the erased notes"
    if result.report_mentions:
        console.print(
            f"Kept reports that name {erased}. No report was changed. "
            "Each command shows the lines, and with --apply it redacts them:",
            soft_wrap=True,
        )
    for mention in result.report_mentions:
        noun = "lines" if re.search(r"\D", mention.lines) else "line"
        command = shlex.join(
            (
                *("creek", "purge", "redact-report", mention.path),
                *("--lines", mention.lines, "--vault", str(vault_path)),
            )
        )
        _print_plain(
            f"  {mention.path}, {noun} {mention.lines.replace(',', ', ')}: {command}"
        )
    for relpath in result.reports_unread:
        _print_plain(
            f"  Creek could not read all of {relpath}, so look there yourself."
        )
    searched = result.fragments_affected and result.operation in _SCOPED_PURGES
    if searched and not (result.report_mentions or result.reports_unread):
        console.print(f"No kept report names {erased}.")


_SCOPED_PURGES: frozenset[str] = frozenset(
    {"fragment", "source", "source-path", "daterange"}
)
"""The purges that search the kept reports. ``vault`` deletes them instead."""


def _print_plain(line: str) -> None:
    """Print vault text or a command as it is: no markup, color or wrapping."""
    console.print(line, markup=False, highlight=False, soft_wrap=True)


def _render_purge_result(result: PurgeResult, vault_path: Path) -> None:
    """Render a purge result as a rich table.

    Args:
        result: The completed purge result.
        vault_path: The vault the purge ran on.
    """
    mode = "[yellow]DRY-RUN[/yellow]" if result.dry_run else "[red]APPLY[/red]"
    console.print(f"\n[bold]Purge {result.operation}[/bold] ({mode})")
    console.print(f"Target: {result.target}")
    console.print(f"Fragments affected: {result.fragments_affected}")
    console.print(f"Wiki-links removed: {result.wikilinks_removed}")
    console.print(f"Markdown links removed: {result.markdown_links_removed}")
    console.print(f"Threads updated: {result.threads_updated}")
    console.print(f"Eddies updated: {result.eddies_updated}")
    if result.classifications_reset:
        console.print(
            f"Classifications reset: {result.classifications_reset}",
        )
    if result.intimate_stubs_removed:
        console.print(
            f"Intimate stubs removed: {result.intimate_stubs_removed}",
        )
    if result.praxis_pages_removed:
        console.print(
            f"Praxis pages removed: {result.praxis_pages_removed}",
        )
    if result.pair_notes_erased:
        console.print(
            f"Paradox and synchronicity notes erased: {result.pair_notes_erased}",
        )
    _render_joined_messages(result)
    if result.ledger_rows_removed:
        console.print(
            f"Ledger rows removed: {result.ledger_rows_removed}",
        )
    if result.meta_artifacts_removed:
        console.print(
            f"Meta artifacts removed: {result.meta_artifacts_removed}",
        )
    _render_voice_purge_notes(result)
    _render_embeddings_purge_shortfall(result)
    _render_deleted_files(result.deleted_files)
    _render_report_mentions(result, vault_path)


def _render_joined_messages(result: PurgeResult) -> None:
    """Say that a joined note goes whole, with every message in it (ADR-0023).

    Args:
        result: The completed purge result.
    """
    if result.joined_messages_erased:
        console.print(
            f"Joined chat messages erased: {result.joined_messages_erased}. "
            "A note made of several messages goes whole, also when you asked "
            "for one of them.",
            soft_wrap=True,
        )


def _render_deleted_files(paths: list[str]) -> None:
    """Print the deleted-path table, capped at :data:`_MAX_DELETED_FILE_ROWS`.

    Args:
        paths: Every path the purge deleted (or would delete).
    """
    if not paths:
        return
    table = Table(title="Deleted files")
    table.add_column("Path", style="dim")
    for path in paths[:_MAX_DELETED_FILE_ROWS]:
        table.add_row(path)
    console.print(table)
    hidden = len(paths) - _MAX_DELETED_FILE_ROWS
    if hidden > 0:
        console.print(f"[dim]... and {hidden} more (of {len(paths)}).[/dim]")


def _confirm(message: str, *, assume_yes: bool) -> bool:
    """Prompt the user for confirmation unless ``assume_yes`` is set.

    Args:
        message: Confirmation message to display.
        assume_yes: If ``True``, skip the prompt and return ``True``.

    Returns:
        Whether the user confirmed the operation.
    """
    if assume_yes:
        return True
    return typer.confirm(message, default=False)


def _build_engine(
    vault: Path | None,
    *,
    dry_run: bool,
) -> PurgeEngine:
    """Construct a :class:`PurgeEngine` rooted at the resolved vault.

    The engine is lock-free by design — the ``/v1`` journal withdraw calls it
    while already holding the content-mutation lock, which is not reentrant —
    so every ``creek purge`` command takes that boundary itself, around its
    engine call only, through :func:`_hold_content_or_exit_1` (#2086).

    The vault layout is validated here, before any command can reach that
    hold: acquiring the lock creates ``00-Creek-Meta/locks/`` and the engine
    writes ``00-Creek-Meta/audit/purge.jsonl``, so a mistyped ``--vault``
    must be refused while it is still untouched (#2086, #2098). The refusal
    keeps the wording the engine's own marker check uses, so every purge
    names a mistyped vault the same way.

    Args:
        vault: Optional explicit vault override.
        dry_run: Whether to preview changes only.

    Returns:
        A ready-to-use :class:`PurgeEngine`.

    Raises:
        typer.Exit: With code ``1`` when the resolved path is not a vault.
    """
    from creek.purge import PurgeEngine as _Engine
    from creek.vault.writer import require_vault_layout

    vault_path = _resolve_vault(vault)
    try:
        require_vault_layout(vault_path)
    except FileNotFoundError as exc:
        console.print(
            f"[red]Aborted: {escape(str(vault_path))} does not appear to be a "
            f"Creek vault ({escape(str(exc))}). Run `creek init --vault <path>` "
            "first, or fix the --vault argument.[/red]",
        )
        raise typer.Exit(code=1) from exc
    return _Engine(vault_path, dry_run=dry_run)


def _render_stand_in_report(report: StandInReport) -> None:
    """Print a reset report's counts per category; never a path or title.

    Args:
        report: What the reset did or, on a dry run, would do.
    """
    verb = "would clear" if report.dry_run else "cleared"
    console.print(f"[bold]Stand-in reset ({verb}, left unverified):[/bold]")
    for category, count in report.counts.items():
        console.print(
            f"  {category.value}: {verb} {count.cleared}, "
            f"left unverified {count.unverified}"
        )


@app.command(name="reset-stand-ins")
def reset_stand_ins_command(
    vault: Path | None = typer.Option(None, help="Obsidian vault path"),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Count what would be cleared; change nothing"
    ),
    yes: bool = typer.Option(
        False, "--yes", "-y", help="Skip the confirmation after the preview"
    ),
) -> None:
    """Clear what the removed rules and keyword stand-ins wrote (#2163).

    Resets ``classification_method: rules`` fragments to unclassified and
    removes the keyword-derived praxis pages, decisions, paradoxes, voice notes
    and voice profiles, so the next model pass redoes them. Model output and your own
    notes are kept; anything whose origin cannot be shown is only counted.
    Without ``--dry-run`` it previews first and asks before applying.
    """
    vault_path = _resolve_vault(vault)
    try:
        with _exit_1_when_content_busy():
            preview = reset_stand_ins(vault_path, dry_run=True)
            _render_stand_in_report(preview)
            if dry_run:
                return
            if not _confirm("Apply this reset? It cannot be undone.", assume_yes=yes):
                console.print("[yellow]Aborted.[/yellow]")
                return
            _render_stand_in_report(reset_stand_ins(vault_path, dry_run=False))
    except ValueError as exc:
        console.print(f"[red]{escape(str(exc))}[/red]")
        raise typer.Exit(code=1) from exc


def _render_superseded_report(report: SupersededReport, *, applied: bool) -> None:
    """Print which pages were archived, and which were left and why.

    Args:
        report: What the run found.
        applied: Whether it moved the pages or only listed them.
    """
    verb = "moved" if applied else "would move"
    for heading, pages in (
        (f"{verb} to 00-Creek-Meta/Archive/", report.archived),
        ("left: edited since Creek wrote them", report.edited),
        ("left: no record of what Creek wrote", report.unproven),
    ):
        console.print(f"[bold]{len(pages)} page(s) {heading}[/bold]")
        for page in pages:
            console.print(f"  {escape(page)}")


@app.command(name="archive-superseded")
def archive_superseded_command(
    vault: Path | None = typer.Option(None, help="Obsidian vault path"),
    apply: bool = typer.Option(
        False, "--apply", help="Move the pages; without it, only list them"
    ),
) -> None:
    """Archive the thread and eddy pages a later link pass replaced (#1381).

    A page is superseded when its id is a hash of its members and no fragment
    cites it any more. It moves to ``00-Creek-Meta/Archive/`` under its own
    vault path, and nothing is deleted. A page you edited, or one written
    before Creek recorded what it wrote, is left where it is and listed.
    """
    from creek.link.superseded import archive_superseded_pages

    vault_path = _resolve_vault(vault)
    try:
        with _exit_1_when_content_busy():
            report = archive_superseded_pages(vault_path, apply=apply)
    except ValueError as exc:
        console.print(f"[red]{escape(str(exc))}[/red]")
        raise typer.Exit(code=1) from exc
    if report.unreadable:
        console.print(
            f"[red]{report.unreadable} note(s) could not be read, so what they "
            "cite is unknown. No page was moved. `creek lint` names them.[/red]"
        )
        raise typer.Exit(code=1)
    _render_superseded_report(report, applied=apply)
    if report.archived and not apply:
        console.print("Nothing has moved. Run again with --apply to move them.")


@purge_app.command(name="fragment")
def purge_fragment(
    fragment_id: str = typer.Argument(..., help="Fragment ID to purge"),
    vault: Path | None = typer.Option(None, help="Obsidian vault path"),
    dry_run: bool = typer.Option(False, help="Preview changes without deleting"),
    yes: bool = typer.Option(
        False,
        "--yes",
        "-y",
        help="Skip interactive confirmation",
    ),
) -> None:
    """Delete a fragment and scrub every reference to it.

    Scrubbing covers (GAP-004): wiki-links by title removed from every
    `.md` file in the vault, plus YAML provenance lists and bare body
    mentions of the fragment ID replaced with ``[purged]`` across
    01-Fragments through 10-Liminal and the deployed Skills tree.
    Embedding-cache rows for the fragment are also dropped (GAP-001).
    If the note carries a ``saved_from.intimate_body_pointer``, the
    pointed-to intimate-body stub under
    ``10-Liminal/Compost/intimate-stubs/`` is deleted too (GAP-012).
    """
    engine = _build_engine(vault, dry_run=dry_run)
    if not dry_run and not _confirm(
        f"Purge fragment {fragment_id!r} and all references?",
        assume_yes=yes,
    ):
        console.print("[yellow]Aborted.[/yellow]")
        return
    with _hold_content_or_exit_1(engine.vault_path):
        result = engine.purge_fragment(fragment_id)
    _render_purge_result(result, engine.vault_path)


def _purge_source_match_modes() -> tuple[str, ...]:
    """Return the canonical ``--match`` modes for ``purge source --source-path``.

    Reuses :data:`creek.purge.engine.SOURCE_PATH_MATCH_MODES` (INC-008
    review nit) so the CLI usage error can never drift from the engine
    validator. Returned as a sorted tuple for deterministic CLI help
    output.
    """
    from creek.purge.engine import SOURCE_PATH_MATCH_MODES

    return tuple(sorted(SOURCE_PATH_MATCH_MODES))


@purge_app.command(name="source")
def purge_source(
    source_type: str | None = typer.Argument(
        None,
        help=(
            "Source platform (e.g. claude, discord). Mutually exclusive "
            "with --source-path."
        ),
    ),
    source_path: str | None = typer.Option(
        None,
        "--source-path",
        help=(
            "Match against source.original_file in each fragment's "
            "frontmatter (INC-008). Use with --match to choose the "
            "comparison mode."
        ),
    ),
    match: str = typer.Option(
        "exact",
        "--match",
        help="How --source-path is compared: exact | substring | regex.",
    ),
    vault: Path | None = typer.Option(None, help="Obsidian vault path"),
    dry_run: bool = typer.Option(False, help="Preview changes without deleting"),
    yes: bool = typer.Option(
        False,
        "--yes",
        "-y",
        help="Skip interactive confirmation",
    ),
) -> None:
    """Delete every fragment ingested from a given source.

    Two modes:

    * Positional ``SOURCE_TYPE`` matches against ``source.platform``
      (e.g. ``claude``, ``discord``) — the original behaviour.
    * ``--source-path`` matches against ``source.original_file`` with
      a configurable ``--match`` mode (INC-008): ``exact`` (default),
      ``substring``, or ``regex``.

    The two are mutually exclusive; pass exactly one. Reference
    scrubbing (GAP-004) runs for every matched fragment: wiki-links
    by title plus word-boundary ID mentions replaced with
    ``[purged]`` across the whole vault. Any matched note carrying a
    ``saved_from.intimate_body_pointer`` also has its intimate-body
    stub under ``10-Liminal/Compost/intimate-stubs/`` deleted (GAP-012).
    """
    if (source_type is None) == (source_path is None):
        console.print(
            "[red]Pass exactly one of SOURCE_TYPE or --source-path.[/red]",
        )
        raise typer.Exit(code=2)
    valid_modes = _purge_source_match_modes()
    if match not in valid_modes:
        console.print(
            f"[red]Unknown --match {match!r}; expected one of "
            f"{', '.join(valid_modes)}.[/red]",
        )
        raise typer.Exit(code=2)

    engine = _build_engine(vault, dry_run=dry_run)
    if source_path is not None:
        try:
            count = engine.count_fragments_from_source_path(
                source_path,
                match=match,
            )
        except ValueError as exc:
            console.print(f"[red]{exc}[/red]")
            raise typer.Exit(code=2) from exc
        target_repr = f"source path {source_path!r} (match={match})"
    else:
        # The XOR guard above guarantees source_type is non-None
        # whenever source_path is None — assert that invariant
        # explicitly so a future refactor that breaks it surfaces
        # immediately rather than silently passing an empty platform.
        assert source_type is not None, (  # nosec B101
            "XOR guard failed: source_type required when source_path is None"
        )
        count = engine.count_fragments_from_source(source_type)
        target_repr = f"source platform {source_type!r}"
    console.print(
        f"[bold]This will delete {count} fragments from {target_repr}.[/bold]",
    )
    if not dry_run and not _confirm("Continue?", assume_yes=yes):
        console.print("[yellow]Aborted.[/yellow]")
        return
    with _hold_content_or_exit_1(engine.vault_path):
        if source_path is not None:
            result = engine.purge_source_path(source_path, match=match)
        else:
            assert source_type is not None, (  # nosec B101
                "XOR guard failed: source_type required when source_path is None"
            )
            result = engine.purge_source(source_type)
    _render_purge_result(result, engine.vault_path)


@purge_app.command(name="classifications")
def purge_classifications(
    vault: Path | None = typer.Option(None, help="Obsidian vault path"),
    dry_run: bool = typer.Option(False, help="Preview changes without deleting"),
    yes: bool = typer.Option(
        False,
        "--yes",
        "-y",
        help="Skip interactive confirmation",
    ),
) -> None:
    """Reset classification fields on every fragment to unclassified."""
    engine = _build_engine(vault, dry_run=dry_run)
    if not dry_run and not _confirm(
        "Reset classifications on every fragment?",
        assume_yes=yes,
    ):
        console.print("[yellow]Aborted.[/yellow]")
        return
    with _hold_content_or_exit_1(engine.vault_path):
        result = engine.purge_classifications()
    _render_purge_result(result, engine.vault_path)


@purge_app.command(name="daterange")
def purge_daterange(
    start: str = typer.Argument(..., help="Start date (YYYY-MM-DD, inclusive)"),
    end: str = typer.Argument(..., help="End date (YYYY-MM-DD, inclusive)"),
    vault: Path | None = typer.Option(None, help="Obsidian vault path"),
    dry_run: bool = typer.Option(False, help="Preview changes without deleting"),
    yes: bool = typer.Option(
        False,
        "--yes",
        "-y",
        help="Skip interactive confirmation",
    ),
) -> None:
    """Delete fragments created within a date range.

    Any deleted note carrying a ``saved_from.intimate_body_pointer``
    also has its intimate-body stub under
    ``10-Liminal/Compost/intimate-stubs/`` deleted (GAP-012).
    """
    from datetime import date as _date

    try:
        start_date = _date.fromisoformat(start)
        end_date = _date.fromisoformat(end)
    except ValueError as exc:
        console.print(f"[red]Invalid date: {exc}[/red]")
        raise typer.Exit(code=2) from exc

    engine = _build_engine(vault, dry_run=dry_run)
    if not dry_run and not _confirm(
        f"Delete fragments created between {start_date} and {end_date}?",
        assume_yes=yes,
    ):
        console.print("[yellow]Aborted.[/yellow]")
        return
    with _hold_content_or_exit_1(engine.vault_path):
        result = engine.purge_daterange(start_date, end_date)
    _render_purge_result(result, engine.vault_path)


@purge_app.command(name="vault")
def purge_vault(
    vault: Path | None = typer.Option(None, help="Obsidian vault path"),
    dry_run: bool = typer.Option(False, help="Preview changes without deleting"),
    confirm_text: str = typer.Option(
        "",
        help=(
            "Must equal 'I understand this is irreversible' "
            "to bypass interactive prompt (requires --force-non-interactive)."
        ),
    ),
    force_non_interactive: bool = typer.Option(
        False,
        "--force-non-interactive",
        help=(
            "Allow vault purge without a TTY. Logs a WARNING. "
            "Required when stdin is piped or redirected."
        ),
    ),
) -> None:
    """Destroy every fragment, thread, and eddy (nuclear option).

    OPS-002 hardening: outside of ``--dry-run``, the command refuses to
    proceed unless either (a) stdin is a real TTY and the operator types
    the absolute vault path, or (b) the operator explicitly opts in with
    ``--force-non-interactive`` and supplies ``--confirm-text``. The
    second path emits a ``WARNING`` log entry so an audit trail records
    the bypass.
    """
    from creek.purge.engine import VAULT_PURGE_CONFIRMATION

    engine = _build_engine(vault, dry_run=dry_run)
    _require_purge_vault_marker(engine.vault_path)

    if dry_run:
        try:
            with _hold_content_or_exit_1(engine.vault_path):
                result = engine.purge_vault(VAULT_PURGE_CONFIRMATION)
        except ValueError as exc:
            console.print(f"[red]Aborted: {exc}[/red]")
            raise typer.Exit(code=1) from exc
        _render_purge_result(result, engine.vault_path)
        return

    interactive = _is_interactive()
    if not interactive and not force_non_interactive:
        console.print(
            "[red]Refusing to purge vault from a non-interactive session. "
            "Pass --force-non-interactive (with caution) to override.[/red]",
        )
        raise typer.Exit(code=1)
    if not interactive and force_non_interactive:
        logger.warning(
            "creek purge vault running non-interactively at %s "
            "via --force-non-interactive",
            engine.vault_path,
        )

    phrase = _resolve_purge_phrase(
        engine_vault_path=engine.vault_path,
        confirm_text=confirm_text,
        interactive=interactive,
    )
    if phrase is None:
        console.print("[red]Aborted: vault path did not match.[/red]")
        raise typer.Exit(code=1)

    try:
        # After the phrase, never around it: on a TTY the phrase is a human
        # typing the vault path, and the lock must not wait on them (#2086).
        with _hold_content_or_exit_1(engine.vault_path):
            result = engine.purge_vault(phrase)
    except ValueError as exc:
        console.print(f"[red]Aborted: {exc}[/red]")
        raise typer.Exit(code=1) from exc
    _render_purge_result(result, engine.vault_path)


@purge_app.command(name="redact-report")
def purge_redact_report(
    report: str = typer.Argument(
        ..., help="Report to redact, relative to the vault, as a purge prints it"
    ),
    lines: str = typer.Option(
        ..., "--lines", help="Lines to redact, such as 14,32,40-52"
    ),
    vault: Path | None = typer.Option(None, help="Obsidian vault path"),
    apply: bool = typer.Option(
        False, "--apply", help="Redact the lines; without it, only show them"
    ),
) -> None:
    """Show or redact lines of a state, lint or review report (#2631).

    A purge keeps past reports and says which of their lines name an erased
    note. This shows those lines and what they would become. With ``--apply``
    each one is replaced whole by ``[redacted by owner]``. That can't be undone.
    """
    from creek.purge import report_redaction

    vault_path = _build_engine(vault, dry_run=not apply).vault_path
    hold = _hold_content_or_exit_1(vault_path) if apply else contextlib.nullcontext()
    try:
        with hold:
            done = report_redaction.redact_report(
                vault_path, report, lines, apply=apply
            )
    except ValueError as exc:
        _print_plain(f"Nothing was changed. {exc}")
        raise typer.Exit(code=1) from exc
    except OSError as exc:
        _print_plain(
            f"Creek could not redact {report} ({type(exc).__name__}). "
            "Look at it before you try again."
        )
        raise typer.Exit(code=1) from exc
    changed = [change for change in done.changes if change.after != change.before]
    if apply:
        _print_plain(f"Redacted {len(changed)} line(s) of {done.path}.")
        return
    _print_plain(done.path)
    for change in done.changes:
        _print_plain(f"{change.number}: {_shown(change.before)}")
        after = _shown(change.after) if change in changed else "(nothing to redact)"
        _print_plain(f"{' ' * len(str(change.number))}  becomes: {after}")
    if changed:
        _print_plain("Nothing was changed. Run it again with --apply to redact.")


def _shown(line: str) -> str:
    """Return a line of a file with nothing in it that a terminal would act on."""
    return "".join(
        char if char.isprintable() else "\N{REPLACEMENT CHARACTER}"
        for char in line.rstrip().expandtabs()
    )


def _require_purge_vault_marker(vault_path: Path) -> None:
    """Refuse ``purge vault`` on a tree without its vault marker, before the hold.

    ``purge vault`` alone demands ``00-Creek-Meta/creek_config.yaml`` (GAP-003)
    on top of the layout :func:`_build_engine` checks. The engine checks it
    too, but only once the content lock is held, and acquiring the lock
    creates ``00-Creek-Meta/locks/``: checked here first, a tree the command
    refuses is left exactly as it was (#2086).

    Args:
        vault_path: Root the purge would wipe.

    Raises:
        typer.Exit: With code ``1`` when the marker file is missing.
    """
    from creek.purge.engine import require_vault_marker

    try:
        require_vault_marker(vault_path)
    except ValueError as exc:
        console.print(f"[red]Aborted: {escape(str(exc))}[/red]")
        raise typer.Exit(code=1) from exc


def _resolve_purge_phrase(
    *,
    engine_vault_path: Path,
    confirm_text: str,
    interactive: bool,
) -> str | None:
    """Return the engine-level confirmation phrase, or ``None`` to abort.

    Three legal paths: (1) operator pre-supplied a *valid*
    ``confirm_text`` for non-interactive use, (2) interactive session
    in which the operator types the absolute vault path, (3) abort.

    Validation happens here at the CLI boundary so an invalid
    ``--confirm-text`` produces a message naming the flag, rather
    than letting :class:`PurgeEngine` raise a generic ``ValueError``
    (which is correct behaviour but reads as an internal error to
    operators).

    Args:
        engine_vault_path: Vault path the engine will operate on (used
            as the prompt's expected literal).
        confirm_text: ``--confirm-text`` value, possibly empty.
        interactive: Whether stdin is a TTY.

    Returns:
        The phrase to pass to ``PurgeEngine.purge_vault`` when accepted,
        or ``None`` when the supplied phrase is wrong or the
        interactive prompt was answered incorrectly.
    """
    from creek.purge.engine import VAULT_PURGE_CONFIRMATION

    if confirm_text:
        if confirm_text != VAULT_PURGE_CONFIRMATION:
            console.print(
                "[red]--confirm-text did not match the required phrase "
                f"{VAULT_PURGE_CONFIRMATION!r}.[/red]",
            )
            return None
        return VAULT_PURGE_CONFIRMATION

    if not interactive:
        return None

    expected = str(engine_vault_path.resolve())
    console.print(
        "[bold red]This will destroy the entire vault contents.[/bold red]",
    )
    typed = typer.prompt(
        f"Type the absolute vault path {expected!r} to continue",
        default="",
        show_default=False,
    )
    if typed.strip() != expected:
        return None
    return VAULT_PURGE_CONFIRMATION


@compost_app.command("calibrate")
def compost_calibrate(
    fixture: Path | None = typer.Option(
        None,
        "--fixture",
        help=(
            "Path to a YAML calibration set of `{id, title, body, expected: "
            "bool}` entries. Defaults to "
            "`tests/fixtures/compost-calibration.yaml`. When omitted *and* "
            "the default fixture is missing, the command falls back to "
            "exemplar-coverage reporting only."
        ),
    ),
    exemplars: Path | None = typer.Option(
        None,
        "--exemplars",
        help=(
            "Path to a custom exemplars YAML. Defaults to the packaged "
            "`creek/generate/exemplars/compost.yaml`."
        ),
    ),
    json_path: Path | None = typer.Option(
        None,
        "--json",
        help=(
            "Write a machine-readable JSON sidecar with the confusion "
            "matrix, metrics, per-stage hit rates, and per-entry breakdown."
        ),
    ),
    embedding_threshold: float = typer.Option(
        0.6,
        "--embedding-threshold",
        help=(
            "Override the embedding-gate cosine floor (default 0.6 — matches "
            "CompostConfig.embedding_threshold). Tighten when scoring shows "
            "the default under-precises against your corpus."
        ),
    ),
    no_verifier: bool = typer.Option(
        False,
        "--no-verifier",
        help=(
            "Skip the LLM verifier stage — score with the embedding gate "
            "only. Useful for offline calibration runs and CI suites with "
            "no API key."
        ),
    ),
    floor_recall: float | None = typer.Option(
        None,
        "--floor-recall",
        help=("CI gate: exit non-zero when recall falls below this value (0.0-1.0)."),
    ),
    floor_precision: float | None = typer.Option(
        None,
        "--floor-precision",
        help=(
            "CI gate: exit non-zero when precision falls below this value (0.0-1.0)."
        ),
    ),
    vault: Path | None = typer.Option(None, help="Obsidian vault path"),
) -> None:
    """Score the compost detector against a labelled fixture.

    Puts every fixture entry to the model, as `creek compost scan` does, or
    to the embedding gate alone with ``--no-verifier``. Then reports the
    confusion matrix, recall, precision, F1, false-positive rate, and
    per-stage hit counts. Pair with
    ``--floor-recall`` and ``--floor-precision`` in CI to fail the build
    when the pipeline regresses against the labelled set.

    With no fixture available, falls back to the exemplar-coverage
    summary so the command still surfaces useful state on first run.

    ``--vault`` picks whose ``creek_config.yaml`` names the embedding and
    verifier models. Without it they come from the working directory's
    own config. The vault's fragments are never read.
    """
    from creek.generate.compost_embedding import load_exemplars

    try:
        loaded = load_exemplars(exemplars)
    except (FileNotFoundError, ValueError) as exc:
        console.print(f"[red]Failed to load exemplars: {exc}[/red]")
        raise typer.Exit(code=2) from exc

    by_texture: dict[str, int] = {}
    for exemplar in loaded:
        by_texture[exemplar.texture] = by_texture.get(exemplar.texture, 0) + 1
    console.print(f"[bold green]Loaded {len(loaded)} compost exemplars.[/bold green]")
    for texture, count in sorted(by_texture.items()):
        console.print(f"  {texture:<20} {count}")

    _run_compost_calibration(
        fixture=fixture,
        exemplars_loaded=loaded,
        json_path=json_path,
        embedding_threshold=embedding_threshold,
        no_verifier=no_verifier,
        floor_recall=floor_recall,
        floor_precision=floor_precision,
        vault=vault,
    )


@contextlib.contextmanager
def _exit_1_when_not_judged() -> Iterator[None]:
    """Stop calibrating, with a plain line, when the model gives no usable answer."""
    from creek.generate.compost_verifier import CompostNotJudgedError

    try:
        yield
    except CompostNotJudgedError as exc:
        console.print(f"[red]Nothing was scored: {escape(str(exc))}.[/red]")
        raise typer.Exit(code=1) from exc


def _run_compost_calibration(
    *,
    fixture: Path | None,
    exemplars_loaded: tuple[CompostExemplar, ...],
    json_path: Path | None,
    embedding_threshold: float,
    no_verifier: bool,
    floor_recall: float | None,
    floor_precision: float | None,
    vault: Path | None,
) -> None:
    """Drive ``creek compost calibrate --fixture`` end-to-end.

    Resolves the fixture path (falling back to the packaged default),
    wires the embedding similarity closure + LLM verifier (or skips the
    verifier under ``--no-verifier``), scores the fixture, and prints
    the report. Optionally writes a JSON sidecar and enforces
    recall/precision floors for CI gating.
    """
    from creek.generate.compost_calibration import (
        DEFAULT_FIXTURE_PATH,
        CompostFloorBreachError,
        assert_floors,
        load_fixture,
        score_compost,
        write_json_sidecar,
    )
    from creek.generate.compost_embedding import make_similarity_fn

    resolved = fixture or DEFAULT_FIXTURE_PATH
    if not resolved.exists():
        if fixture is None:
            console.print(
                "\nNo --fixture supplied and the packaged default at "
                f"{DEFAULT_FIXTURE_PATH} was not found (this happens under a "
                "wheel install). Pass --fixture path/to/fixture.yaml to score "
                "against your own labelled set.",
            )
            return
        console.print(f"[red]Compost fixture not found: {resolved}[/red]")
        raise typer.Exit(code=2)

    try:
        entries = load_fixture(resolved)
    except (FileNotFoundError, ValueError) as exc:
        console.print(f"[red]Failed to load compost fixture: {exc}[/red]")
        raise typer.Exit(code=2) from exc

    config = _load_config_for_vault(vault)

    linker = EmbeddingLinker(config=config.embeddings)
    similarity_fn = make_similarity_fn(exemplars_loaded, linker)

    verifier = None if no_verifier else _build_compost_verifier(config)

    with _exit_1_when_not_judged():
        report = score_compost(
            entries,
            similarity_fn=similarity_fn,
            verifier=verifier,
            embedding_threshold=embedding_threshold,
        )
    console.print("")
    console.print(report.render())

    if json_path is not None:
        write_json_sidecar(report, json_path)
        console.print(f"\n[green]JSON sidecar written: {json_path}[/green]")

    if floor_recall is not None or floor_precision is not None:
        try:
            assert_floors(
                report,
                floor_recall=floor_recall,
                floor_precision=floor_precision,
            )
        except CompostFloorBreachError as exc:
            console.print(f"[red]{exc}[/red]")
            raise typer.Exit(code=1) from None


def _build_compost_verifier(config: CreekConfig) -> SupportsVerifyCompost | None:
    """Construct the production LLM verifier, or ``None`` if it can't be built.

    ``creek compost calibrate`` runs in environments where the configured
    ``generation`` provider's credentials (or local host) may or may not be
    present; rather than fail loud, fall back to embedding-only scoring with a
    console note so the operator can re-run with the verifier once the provider
    is ready.
    """
    from creek.classify.llm import build_provider
    from creek.generate.compost_verifier import LLMCompostVerifier

    # Provider-neutral (#667): build the configured ``generation`` provider
    # (#646) and gate on availability so any backend (Ollama / OpenAI / Gemini /
    # Anthropic) degrades the same way. A cloud provider validates its env in the
    # constructor and may raise (build_provider contract); a local provider
    # constructs but reports ``available is False`` when its host is down or its
    # configured model is not installed — both fall back to embedding-only
    # scoring.
    #
    # `PrivacyTier.OPEN`, stated explicitly because the router requires a tier
    # (#1948), and this is *not* the same class of site as the
    # `creek compile` bug (#962). The only call site is
    # `_run_compost_calibration` above, reached only from `creek compost
    # calibrate`, and the verifier this builds only ever sees
    # `CompostCalibrationEntry` fields loaded from a YAML fixture — it never
    # reads the vault, so no fragment tier exists to thread.
    #
    # Durable caveat: `creek.generate.compost.CompostDetector` accepts a
    # `verifier`, so if a vault-scanning compost path ever wires this builder
    # in, its input becomes fragment content and this call MUST resolve with
    # that content's tier. Re-derive it there rather than assuming this comment
    # still holds.
    try:
        provider = build_provider(
            config.model_router.resolve("generation", PrivacyTier.OPEN)
        )
    except RuntimeError as exc:
        console.print(
            f"[yellow]Skipping LLM verifier — provider unavailable: {exc}[/yellow]",
        )
        return None
    if not provider.available:
        console.print(
            "[yellow]Skipping LLM verifier — provider prerequisites unmet "
            "(missing key/consent, local host unreachable, or configured model "
            "not installed).[/yellow]",
        )
        return None
    return LLMCompostVerifier(provider=provider)


def _build_compost_similarity_fn(
    config: CreekConfig,
    vault_path: Path,
) -> Callable[[str], float]:
    """Build the embedding-gate closure ``creek compost scan`` scores fragments with.

    Split out of the command body so tests can substitute a deterministic
    stub — the real closure loads a sentence-transformers model, which is far
    too heavy for CLI wiring tests.

    ``compost.exemplars_relpath`` is resolved against *vault_path*, matching
    the field's own "vault-relative" contract and the handling its sibling
    ``compost.review_queue_relpath`` already gets. Resolving it against the
    process CWD instead would make the command depend on the operator's shell
    location: a ``FileNotFoundError`` when run from elsewhere, or — worse,
    silently — whatever same-named file happened to sit in that directory.

    Args:
        config: The loaded Creek config; supplies the embedding settings and,
            when set, ``compost.exemplars_relpath``.
        vault_path: Vault root that ``exemplars_relpath`` hangs off.

    Returns:
        A closure mapping fragment text to its maximum cosine similarity
        against the compost exemplar set.
    """
    from creek.generate.compost_embedding import load_exemplars, make_similarity_fn

    relpath = config.compost.exemplars_relpath
    exemplars_path = vault_path / relpath if relpath else None
    try:
        exemplars = load_exemplars(exemplars_path)
    except (FileNotFoundError, ValueError) as exc:
        # Same failure mode, same message as `compost_calibrate` — a config
        # typo should read as a config typo, not as a Python traceback.
        console.print(f"[red]Failed to load exemplars: {exc}[/red]")
        raise typer.Exit(code=2) from exc
    return make_similarity_fn(exemplars, EmbeddingLinker(config=config.embeddings))


def _refuse_scan_without_verifier(detail: str) -> NoReturn:
    """Abort ``creek compost scan`` when the LLM verifier cannot be built.

    ``creek compost calibrate`` degrades to embedding-only scoring in this
    situation, which is harmless because it only prints a number. ``scan``
    *writes to the vault*, so the same fallback would file unverified
    embedding hits as canonical compost — asserting a finding the pipeline
    never actually made. Refusing keeps the vault honest and leaves the
    operator a deliberate opt-in.

    Args:
        detail: Why the verifier is unavailable, shown to the operator.

    Raises:
        typer.Exit: Always, with code 2 (matching the command's other
            configuration failures).
    """
    console.print(f"[red]Cannot verify compost candidates: {detail}[/red]")
    console.print(
        "Set the provider credentials (API key + CREEK_CLOUD_CONSENT=1 for a "
        "cloud provider), or start the local host and install its configured "
        "model; alternatively, re-run with "
        "[bold]--no-llm[/bold] to file unverified candidates to the review "
        "queue instead.",
    )
    raise typer.Exit(code=2)


def _build_scan_verifier(config: CreekConfig) -> SupportsVerifyCompost:
    """Construct the vault-scanning compost verifier, or refuse to scan.

    This is the tier-aware builder the durable caveat on
    :func:`_build_compost_verifier` asks for. That function feeds the verifier
    YAML-fixture text and so needs no tier; **this** one feeds it real fragment
    bodies, so the routing call must state a tier ceiling rather than pass
    ``None``.

    The ceiling is ``Personal``, and it is a derived fact rather than a guess:
    :func:`creek.generate.compost_scan.run_compost_scan` forces
    ``skip_intimate=True`` — not read from config, so no config edit or flag can
    turn it off — which means an ``Intimate`` fragment is dropped before the
    embedding gate, let alone the verifier. ``Personal`` is therefore the most
    sensitive tier that can physically reach this provider. Issue #1311 moved
    that drop from inside the fragment detector to the detection *boundary*
    and made an undeclared ``privacy_tier`` fail closed to ``Intimate``, so
    the derivation is strictly stronger than when it was written. Should that
    forced flag ever become configurable, this resolve call must be re-derived
    per-fragment instead of hoisted here.

    Unlike :func:`_build_compost_verifier`, an unavailable provider is fatal —
    see :func:`_refuse_scan_without_verifier`.

    Args:
        config: The loaded Creek config, supplying the model router.

    Returns:
        A ready :class:`~creek.generate.compost_verifier.LLMCompostVerifier`.

    Raises:
        typer.Exit: When the provider cannot be built or reports its
            prerequisites unmet.
    """
    from creek.classify.llm import build_provider
    from creek.generate.compost_verifier import LLMCompostVerifier

    llm_config = config.model_router.resolve("generation", PrivacyTier.PERSONAL)
    try:
        provider = build_provider(llm_config)
    except RuntimeError as exc:
        _refuse_scan_without_verifier(str(exc))
    if not provider.available:
        _refuse_scan_without_verifier(
            "provider prerequisites unmet (missing API key, missing cloud "
            "consent, local host unreachable, or configured model not installed)",
        )
    return LLMCompostVerifier(provider=provider)


def _approve_compost_plan(
    plan: CompostScanPlan, *, dry_run: bool, assume_yes: bool
) -> bool:
    """Print what a scan will ask of the model and, at a TTY, confirm it.

    A scheduler has nobody to answer, so without a TTY the scan goes ahead, as
    `creek sync --tier B` does.

    Args:
        plan: What the scan found to do.
        dry_run: Whether this is the estimate only.
        assume_yes: Whether ``--yes`` waived the question.

    Returns:
        Whether to go ahead.
    """
    console.print(
        f"[bold]Candidates:[/bold] {plan.fragment_candidates} fragment, "
        f"{plan.thread_candidates} thread, {plan.project_candidates} project",
    )
    console.print(f"[bold]LLM calls this run:[/bold] {plan.llm_calls}")
    if dry_run:
        return False
    if plan.llm_calls == 0 or not _is_interactive():
        return True
    return _confirm("Continue?", assume_yes=assume_yes)


def _render_compost_scan(result: CompostScanResult) -> None:
    """Print what a scan wrote, what it skipped and what went unread."""
    console.print(
        f"[green]Composted:[/green] {len(result.composted)} note(s) → "
        "10-Liminal/Compost/",
    )
    console.print(
        f"[yellow]Queued for review:[/yellow] {len(result.review_queued)} note(s)",
    )
    if result.unread:
        console.print(
            f"[yellow]Not read:[/yellow] the model gave no usable answer about "
            f"{result.unread} note(s). Run the command again to ask about them; "
            "the ones it did read are not asked about twice.",
        )


def _print_compost_paths(
    heading: str,
    paths: Sequence[Path],
    vault_path: Path,
) -> None:
    """Print *heading* with a count, then each path, vault-relative."""
    if not paths:
        return
    console.print(f"[bold]{heading}:[/bold] {len(paths)}")
    for path in paths:
        console.print(f"  {escape(str(path.relative_to(vault_path)))}", soft_wrap=True)


def _render_compost_rewrite(plan: CompostRewritePlan, vault_path: Path) -> None:
    """Print what cleaning the compost notes changes, and what it leaves."""
    _print_compost_paths("Remove", plan.removals, vault_path)
    _print_compost_paths(
        "Rewrite",
        [path for path, _candidate, _composted in plan.rewrites],
        vault_path,
    )
    if plan.report_stale:
        console.print("[bold]Regenerate:[/bold] the compost report")
    _print_compost_paths(
        "Edited by hand, so left for you to fix",
        plan.edited,
        vault_path,
    )
    _print_compost_paths(
        "Not checked, because a source or fragment they name is not in the vault",
        plan.unverified,
        vault_path,
    )
    if not plan.changes_anything:
        console.print("[green]No compost note needs changing.[/green]")


@compost_app.command("rewrite")
def compost_rewrite(
    vault: Path | None = typer.Option(None, help="Obsidian vault path"),
    apply: bool = typer.Option(
        False,
        "--apply",
        help="Make the changes. Without it, they are only listed.",
    ),
    yes: bool = typer.Option(
        False, "--yes", "-y", help="Skip the confirmation before applying"
    ),
) -> None:
    """Clean compost notes that name intimate or paradox fragments.

    `creek compost scan` no longer writes such notes, but it cannot repair one
    an older version wrote. This removes a note that would not be written
    today, rebuilds one that names a fragment it should not, and renames one
    whose source has a new title. It covers `10-Liminal/Compost/` and the
    review queue, then brings `_Compost-Report.md` up to date.

    It only lists the changes until you pass `--apply`. A note you edited is
    never changed: it is listed for you to fix yourself. No model is used.
    """
    from creek.generate.compost_rewrite import (
        apply_compost_rewrite,
        plan_compost_rewrite,
    )

    config = _load_config_for_vault(vault).compost
    vault_path = _resolve_vault(vault)
    plan = plan_compost_rewrite(vault_path, config=config)
    _render_compost_rewrite(plan, vault_path)
    if not plan.changes_anything:
        return
    if not apply:
        console.print("[dim]Nothing written. Pass --apply to do it.[/dim]")
        return
    if not _confirm("Apply these changes? They cannot be undone.", assume_yes=yes):
        console.print("[yellow]Aborted.[/yellow]")
        return
    with _hold_content_or_exit_1(vault_path):
        # Planned again under the lock: the list was shown, and the question
        # asked, without it. Anything but the same plan was never agreed to.
        if plan_compost_rewrite(vault_path, config=config) != plan:
            console.print(
                "[red]The vault changed while you were deciding. Nothing was "
                "written; run the command again.[/red]",
            )
            raise typer.Exit(code=1)
        apply_compost_rewrite(vault_path, plan)
    console.print("[bold green]Compost notes cleaned.[/bold green]")


@compost_app.command("scan")
def compost_scan(
    vault: Path | None = typer.Option(None, help="Obsidian vault path"),
    no_llm: bool = typer.Option(
        False,
        "--no-llm",
        help=(
            "Use no model: find notes by how close they come to a few example "
            "passages, which misses most. What it finds goes to the review "
            "queue rather than to compost."
        ),
    ),
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        help=(
            "Print the candidate counts and the LLM-call estimate, then stop "
            "without verifying or writing anything."
        ),
    ),
    embedding_threshold: float | None = typer.Option(
        None,
        "--embedding-threshold",
        help=(
            "With --no-llm, how close to an example a note must come "
            "(default: `compost.embedding_threshold`, 0.6)."
        ),
    ),
    yes: bool = typer.Option(
        False, "--yes", "-y", help="Skip the confirmation before asking the model"
    ),
) -> None:
    """Scan the vault for composted ideas and write `10-Liminal/Compost/` notes.

    Dormant threads, projects that have gone quiet, and notes about something
    you gave up become compost notes preserving what each idea was, why it
    faded, and what energy remains.

    The model reads every note, one call each, and the number is shown before
    the first one. A note about something dropped is filed; one the model
    answers both ways about goes to the review queue for you to decide.
    `--no-llm` uses no model and files what little it finds to the review
    queue, because a resemblance on its own is a suspicion rather than a
    finding.

    Intimate-tier notes are left out and never reach a provider. Running it
    again asks only about notes that are new or that you changed.

    Setting `compost.llm_verification: false` in `creek_config.yaml` has the
    same effect as passing `--no-llm` on every run.
    """
    from creek.generate.compost_scan import run_compost_scan

    config = _load_config_for_vault(vault)
    vault_path = _resolve_vault(vault)

    compost_config = config.compost
    if embedding_threshold is not None:
        compost_config = compost_config.model_copy(
            update={"embedding_threshold": embedding_threshold},
        )

    # `--no-llm` is the per-run form of `compost.llm_verification: false`;
    # either one declares an offline pass, so honour whichever is set rather
    # than building (and then refusing on) a provider the operator never
    # asked for.
    verify_with_llm = not no_llm and compost_config.llm_verification

    # A dry run never calls the verifier, so it must not require one to exist.
    # Demanding credentials to print a cost estimate would defeat the estimate:
    # not-yet-configured is exactly when an operator wants to see the number.
    # `will_verify` keeps the quoted count honest despite the skipped build.
    verifier = _build_scan_verifier(config) if verify_with_llm and not dry_run else None
    similarity_fn = (
        None if verify_with_llm else _build_compost_similarity_fn(config, vault_path)
    )
    approved = False

    def _approve(plan: CompostScanPlan) -> bool:
        nonlocal approved
        approved = _approve_compost_plan(plan, dry_run=dry_run, assume_yes=yes)
        return approved

    result = run_compost_scan(
        vault_path,
        similarity_fn=similarity_fn,
        config=compost_config,
        verifier=verifier,
        will_verify=verify_with_llm,
        approve=_approve,
    )
    console.print(
        f"[dim]{result.skipped_existing} already composted and "
        f"{result.skipped_judged} already read, skipped.[/dim]"
    )
    if not approved:
        said = "Dry run" if dry_run else "Stopped"
        console.print(f"[dim]{said}: nothing written.[/dim]")
        return
    _render_compost_scan(result)
