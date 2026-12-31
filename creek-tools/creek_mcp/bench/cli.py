"""Command line for the capacity harness: ``python -m creek_mcp.bench``.

Six subcommands:

- ``reflect`` runs the capacity sweeps and writes a :class:`BenchReport`.
  ``--mode fake`` (the default) is hermetic; ``--mode live`` drives an
  operator-supplied Ollama and requires ``--model``, ``--digest`` and
  ``--git-sha`` (``scripts/bench.sh`` supplies the last from the checkout).
- ``cost`` models cost from an operator price sheet: a Fly Machine-month per
  account by default, or — with ``--metered-model`` and ``--token-report`` —
  ADR-0016's metered per-token pool, priced from the *measured* token block in
  a benchmark report. A report whose basis is not ``provider_reported`` is
  refused: a fake run's byte bound and an absent measurement are not prices.
- ``eval`` ranks candidate models on the voice-fidelity eval (#1989).
  ``--mode fake --judge hermetic`` (the defaults) is hermetic; reaching a
  provider takes ``--mode live`` or ``--judge routed`` plus named credentials.
  Its flags and refusals live in :mod:`creek_mcp.bench.eval.command`.
- ``letters`` writes the letter prompt used before #2530 and the one used now,
  side by side, for a set of invented pages (#2532). ``--mode live`` writes the
  letters themselves, on ``eval``'s terms. See :mod:`creek_mcp.bench.letters`.
- ``sorting`` asks up to three models for the phase and dosage of the owner's
  published posts and counts how often each agrees with the owner. It sends
  nothing to a cloud model without ``--send-published-posts``. See
  :mod:`creek_mcp.bench.sorting`.
- ``pipeline`` measures the classify pass and the link stages over a synthetic
  vault of ``--fragments`` fragments, each stage in a fresh process, and
  writes a :class:`~creek_mcp.bench.pipeline.report.PipelineReport` (#2205).
  ``--envelope`` turns a breach of the stated bounds into exit ``3``.

Exit codes: ``0`` success; ``2`` refusal — a fixed message naming the flag or
field at fault, never the value; ``1`` any other failure, named by exception
type only; ``3`` (``pipeline --envelope``) the run finished outside the
envelope, each breach named on stderr and the report still written. Every
refusal happens before a request is sent or a corpus is written. The corpus
lives in a :class:`tempfile.TemporaryDirectory` that is removed when the run
ends.
"""

from __future__ import annotations

import argparse
import sys
import tempfile
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Final

import httpx
from pydantic import ValidationError

from creek._pacing import MANAGED_VAULT_CPU_DUTY_CYCLE
from creek_mcp.bench import HARNESS_VERSION
from creek_mcp.bench.cost import (
    DEFAULT_MONTHLY_REFLECTION_CAP,
    Allocation,
    AllowanceUse,
    DutyBand,
    cost_bands,
    load_price_sheet,
    metered_estimate,
)
from creek_mcp.bench.eval.command import add_eval_arguments, run_eval_command
from creek_mcp.bench.fake import FakePool, fake_factory
from creek_mcp.bench.letters import add_letters_arguments, run_letters_command
from creek_mcp.bench.local_only import (
    LocalOnlyFactory,
    refuse_cloud_tag,
    require_local_target,
)
from creek_mcp.bench.metadata import RunMetadata
from creek_mcp.bench.ollama_client import BenchOllamaClient
from creek_mcp.bench.pipeline.corpus import DEFAULT_WORDS, SHAPES
from creek_mcp.bench.pipeline.report import (
    DEFAULT_CLUSTER_SIZE,
    DEFAULT_ENVELOPE,
    Envelope,
    RunFacts,
    write_pipeline_report,
)
from creek_mcp.bench.pipeline.report import (
    Workload as PipelineWorkload,
)
from creek_mcp.bench.pipeline.run import FreshProcessRunner, run_pipeline_bench
from creek_mcp.bench.pool_client import BenchPoolClient
from creek_mcp.bench.report import load_report, write_report
from creek_mcp.bench.runner import Backend, BenchPlan, Workload, run_bench
from creek_mcp.bench.sorting import add_sorting_arguments, run_sorting_command

if TYPE_CHECKING:
    from collections.abc import Sequence

    from creek_mcp.bench.cost import PriceSheet
    from creek_mcp.bench.pipeline.run import StageRunner

EXIT_OK: Final[int] = 0
EXIT_FAILED: Final[int] = 1
EXIT_REFUSED: Final[int] = 2
EXIT_OUTSIDE_ENVELOPE: Final[int] = 3

_DEFAULT_OLLAMA_URL: Final[str] = "http://127.0.0.1:11434"
_DEFAULT_POOL_URL: Final[str] = "http://127.0.0.1:8080"
_DEFAULT_NUM_CTX: Final[int] = 8192
_DEFAULT_NUM_PREDICT: Final[int] = 128
_DEFAULT_DUTY_LOW: Final[str] = "0.05"
_DEFAULT_DUTY_HIGH: Final[str] = "1"
_FAKE_MODEL_TAG: Final[str] = "fake"
_FAKE_POOL_VENDOR: Final[str] = "fake"
_POOL_URL_FLAG: Final[str] = "--pool-url"
_CORPUS_DIR: Final[str] = "corpus"
_LIVE_REQUIRES: Final[tuple[tuple[str, str], ...]] = (
    ("model", "--model"),
    ("digest", "--digest"),
    ("git_sha", "--git-sha"),
)
_POOL_REQUIRES: Final[tuple[tuple[str, str], ...]] = (
    ("pool_identity", "--pool-identity"),
)
_POOL_LIVE_REQUIRES: Final[tuple[tuple[str, str], ...]] = (
    ("pool_vendor", "--pool-vendor"),
)
_ALLOWANCE_FLAGS: Final[tuple[str, ...]] = (
    "--allowance",
    "--seconds-per-reflection",
    "--linger-seconds",
)
_METERED_FLAGS: Final[tuple[str, ...]] = ("--metered-model", "--token-report")
_METERED_ONLY_FLAGS: Final[tuple[tuple[str, str, object], ...]] = (
    ("metered_currency", "--metered-currency", "USD"),
    ("monthly_cap", "--monthly-cap", DEFAULT_MONTHLY_REFLECTION_CAP),
    ("tokens_spent_input", "--tokens-spent-input", 0),
    ("tokens_spent_output", "--tokens-spent-output", 0),
)
"""Flags that mean nothing to the Machine-month shape, with their defaults.

Given without the metered pair they would be silently ignored, and a cost flag
that looks applied but is not is exactly the shape of a wrong number someone
budgets against. Refused instead.
"""
_MACHINE_MONTH_ONLY_FLAGS: Final[tuple[tuple[str, str, object, str | None], ...]] = (
    ("allowance", "--allowance", None, "--monthly-cap"),
    ("seconds_per_reflection", "--seconds-per-reflection", None, None),
    ("linger_seconds", "--linger-seconds", None, None),
    ("duty_low", "--duty-low", Decimal(_DEFAULT_DUTY_LOW), None),
    ("duty_high", "--duty-high", Decimal(_DEFAULT_DUTY_HIGH), None),
    ("cpu_kind", "--cpu-kind", None, None),
    ("cpus", "--cpus", None, None),
    ("memory_mb", "--memory-mb", None, None),
    ("rootfs_gb", "--rootfs-gb", None, None),
    ("volume_gb", "--volume-gb", None, None),
)
"""Flags that mean nothing to the metered shape: name, default, replacement.

The same guard in the other direction (#1925). ``--allowance 100`` beside the
metered pair was dropped and the estimate priced the default cap of 20, so the
account-month figure read five times too low. The last element names the
metered flag that does the same job, or is ``None`` when metering has no such
idea: a per-token pool has no machine to size and no duty cycle.
"""
_FAILURES: Final[tuple[type[BaseException], ...]] = (
    OSError,
    RuntimeError,
    MemoryError,
    httpx.HTTPError,
)


class _RefusalError(ValueError):
    """A flag-level refusal raised before any work starts."""


def _int_list(text: str) -> tuple[int, ...]:
    """Parse ``1,2,4`` into ``(1, 2, 4)``; an empty string is no levels."""
    try:
        return tuple(int(part) for part in text.split(",") if part.strip())
    except ValueError as exc:
        msg = "expected comma-separated integers"
        raise argparse.ArgumentTypeError(msg) from exc


def _add_workload_flags(parser: argparse.ArgumentParser) -> None:
    """Register the sweep-shaping flags of ``reflect``."""
    defaults = Workload()
    parser.add_argument("--seed", type=int, default=defaults.seed)
    parser.add_argument("--entries", type=int, default=defaults.entries)
    parser.add_argument("--words-per-entry", type=int, default=defaults.words_per_entry)
    parser.add_argument("--query-words", type=int, default=defaults.query_words)
    parser.add_argument("--cold-trials", type=int, default=defaults.cold_trials)
    parser.add_argument("--warm-trials", type=int, default=defaults.warm_trials)
    parser.add_argument(
        "--context-sizes", type=_int_list, default=defaults.context_sizes
    )
    parser.add_argument(
        "--concurrency", type=_int_list, default=defaults.concurrency_levels
    )
    parser.add_argument("--idle-cycles", type=int, default=defaults.idle_cycles)
    parser.add_argument("--idle-seconds", type=float, default=defaults.idle_seconds)


def _add_reflect(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> None:
    """Register the ``reflect`` subcommand."""
    parser = subparsers.add_parser("reflect", help="run the capacity sweeps")
    parser.add_argument("--mode", choices=("fake", "live"), default="fake")
    parser.add_argument(
        "--provider",
        choices=("ollama", "pool"),
        default="ollama",
        help="which runtime to measure; 'pool' drives the shared inference pool",
    )
    parser.add_argument("--grounding", choices=("none", "default"), default=None)
    parser.add_argument("--ollama-url", default=_DEFAULT_OLLAMA_URL)
    parser.add_argument("--pool-url", default=_DEFAULT_POOL_URL)
    parser.add_argument(
        "--pool-identity",
        default=None,
        help="the identity every pool request names and every answer must echo",
    )
    parser.add_argument(
        "--pool-vendor", default=None, help="short label for whose pool was measured"
    )
    parser.add_argument(
        "--allow-remote-host",
        action="store_true",
        help="measure an endpoint that is not loopback or private (recorded)",
    )
    parser.add_argument("--model", default=None)
    parser.add_argument("--digest", default=None)
    parser.add_argument("--git-sha", default=None)
    parser.add_argument("--num-ctx", type=int, default=_DEFAULT_NUM_CTX)
    parser.add_argument("--num-predict", type=int, default=_DEFAULT_NUM_PREDICT)
    parser.add_argument(
        "--cpu-kind", choices=("shared", "performance", "unknown"), default="unknown"
    )
    parser.add_argument(
        "--model-store-path",
        type=Path,
        default=None,
        help="directory holding the model weights; its free disk is reported",
    )
    parser.add_argument("--out", type=Path, required=True)
    _add_workload_flags(parser)


def _add_cost(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """Register the ``cost`` subcommand."""
    parser = subparsers.add_parser("cost", help="model USD per account-month")
    parser.add_argument("--price-file", type=Path, required=True)
    parser.add_argument("--today", type=date.fromisoformat, default=None)
    parser.add_argument("--duty-low", type=Decimal, default=Decimal(_DEFAULT_DUTY_LOW))
    parser.add_argument(
        "--duty-high", type=Decimal, default=Decimal(_DEFAULT_DUTY_HIGH)
    )
    parser.add_argument("--cpu-kind", choices=("shared", "performance"), default=None)
    for flag in ("--cpus", "--memory-mb", "--rootfs-gb", "--volume-gb"):
        parser.add_argument(flag, type=int, default=None)
    parser.add_argument("--allowance", type=int, default=None)
    parser.add_argument("--seconds-per-reflection", type=Decimal, default=None)
    parser.add_argument("--linger-seconds", type=Decimal, default=None)
    parser.add_argument(
        "--metered-model",
        default=None,
        help="price ADR-0016's per-token pool for this model id",
    )
    parser.add_argument(
        "--token-report",
        type=Path,
        default=None,
        help="benchmark report whose measured token block prices the pool",
    )
    parser.add_argument("--metered-currency", choices=("USD", "EUR"), default="USD")
    parser.add_argument(
        "--monthly-cap", type=int, default=DEFAULT_MONTHLY_REFLECTION_CAP
    )
    parser.add_argument("--tokens-spent-input", type=int, default=0)
    parser.add_argument("--tokens-spent-output", type=int, default=0)
    parser.add_argument("--out", type=Path, required=True)


def _add_eval(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """Register the ``eval`` subcommand."""
    parser = subparsers.add_parser(
        "eval", help="rank models on the voice-fidelity eval"
    )
    add_eval_arguments(parser)


def _add_pipeline(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> None:
    """Register the ``pipeline`` subcommand."""
    parser = subparsers.add_parser(
        "pipeline", help="measure CPU and peak memory per pipeline stage"
    )
    parser.add_argument("--fragments", type=int, required=True)
    parser.add_argument("--dims", type=int, default=DEFAULT_ENVELOPE.dims)
    parser.add_argument("--shape", choices=SHAPES, default="bunched")
    parser.add_argument("--words", type=int, default=DEFAULT_WORDS)
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--cluster-size", type=int, default=DEFAULT_CLUSTER_SIZE)
    parser.add_argument("--duty", type=float, default=MANAGED_VAULT_CPU_DUTY_CYCLE)
    parser.add_argument(
        "--stage-cpu-limit",
        type=int,
        default=None,
        help="stop a stage after this many CPU-seconds and report it unfinished",
    )
    parser.add_argument(
        "--envelope",
        action="store_true",
        help="exit 3 when any stage exceeds the memory or CPU bound",
    )
    parser.add_argument(
        "--max-stage-rss-mb",
        type=int,
        default=DEFAULT_ENVELOPE.max_stage_peak_rss_mb,
    )
    parser.add_argument(
        "--max-first-pass-cpu-seconds",
        type=int,
        default=DEFAULT_ENVELOPE.max_first_pass_cpu_seconds,
    )
    parser.add_argument("--git-sha", default=None)
    parser.add_argument("--out", type=Path, required=True)


def _parser() -> argparse.ArgumentParser:
    """Build the argument parser."""
    parser = argparse.ArgumentParser(
        prog="python -m creek_mcp.bench", description=__doc__.splitlines()[0]
    )
    subparsers = parser.add_subparsers(dest="command", required=True)
    _add_reflect(subparsers)
    _add_cost(subparsers)
    _add_eval(subparsers)
    add_letters_arguments(
        subparsers.add_parser("letters", help="read letters before and now, in pairs")
    )
    add_sorting_arguments(
        subparsers.add_parser("sorting", help="compare models with your own sorting")
    )
    _add_pipeline(subparsers)
    return parser


def _require_flags(
    args: argparse.Namespace, required: tuple[tuple[str, str], ...], reason: str
) -> None:
    """Refuse when any flag *reason* makes mandatory was not supplied.

    Raises:
        _RefusalError: Naming the first absent flag, never its value.
    """
    for attribute, flag in required:
        if getattr(args, attribute) is None:
            msg = f"{flag} is required for {reason}"
            raise _RefusalError(msg)


def _provider(args: argparse.Namespace) -> str:
    """Return which provider actually serves the trials.

    ``--provider`` names the runtime to measure; the hermetic mode substitutes
    the local fake for Ollama, but *not* for the pool, whose refusal and
    identity paths are exactly what the fake pool exists to exercise.
    """
    if args.provider == "pool":
        return "pool"
    return "ollama" if args.mode == "live" else "fake"


def _model_tag(args: argparse.Namespace) -> str:
    """Return the model tag the run drove, defaulting to the fake's."""
    return args.model or _FAKE_MODEL_TAG


def _endpoint_scope(args: argparse.Namespace, provider: str) -> str:
    """Classify where a live run's requests go; a fake run sends none.

    A pool endpoint is deliberately remote (ADR-0016 Decision 6), so the same
    check runs against ``--pool-url`` and the operator opts in with
    ``--allow-remote-host``; the report then records ``remote``.
    """
    if args.mode != "live":
        return "fake"
    if provider == "pool":
        return require_local_target(
            args.pool_url,
            _model_tag(args),
            allow_remote=args.allow_remote_host,
            flag=_POOL_URL_FLAG,
        )
    return require_local_target(
        args.ollama_url, args.model, allow_remote=args.allow_remote_host
    )


def _metadata(args: argparse.Namespace) -> RunMetadata:
    """Build run metadata, refusing a run missing a pinning flag."""
    live = args.mode == "live"
    provider = _provider(args)
    if live:
        _require_flags(args, _LIVE_REQUIRES, "--mode live")
    if provider == "pool":
        _require_flags(args, _POOL_REQUIRES, "--provider pool")
        if live:
            _require_flags(args, _POOL_LIVE_REQUIRES, "--provider pool --mode live")
        refuse_cloud_tag(_model_tag(args))
    pooled = provider == "pool"
    return RunMetadata.model_validate(
        {
            "mode": args.mode,
            "provider": provider,
            "endpoint_scope": _endpoint_scope(args, provider),
            "grounding": args.grounding or ("default" if live else "none"),
            "model_tag": _model_tag(args) if live or pooled else _FAKE_MODEL_TAG,
            "pool_vendor": (args.pool_vendor or _FAKE_POOL_VENDOR) if pooled else None,
            "pool_identity": args.pool_identity if pooled else None,
            "weights_digest": None if pooled else args.digest,
            "measurement_set_digest": args.digest if pooled else None,
            "num_ctx": args.num_ctx,
            "num_predict": args.num_predict,
            "harness_version": HARNESS_VERSION,
            "git_sha": args.git_sha,
        }
    )


def _pool_backend(args: argparse.Namespace) -> Backend:
    """Build the pool backend; hermetic unless the mode is live.

    In the hermetic mode the client dials an in-process :class:`FakePool`, so
    every sweep and every refusal path runs with no vendor contacted and
    nothing billed (ADR-0016 Decision 4). The live path is the same client
    with no transport injected.

    :func:`_run_reflect` builds the metadata first, so ``--pool-identity`` is
    already known to be present by the time this runs; that ordering is what
    makes the pin non-optional, so do not reorder it.
    """
    fake = (
        None
        if args.mode == "live"
        else FakePool(
            identity=args.pool_identity,
            model_tag=_model_tag(args),
            measurement_digest=args.digest,
        )
    )
    client = BenchPoolClient(
        args.pool_url,
        _model_tag(args),
        identity=args.pool_identity,
        num_ctx=args.num_ctx,
        num_predict=args.num_predict,
        measurement_digest=args.digest,
        transport=None if fake is None else fake.transport(),
    )
    return Backend(
        factory=LocalOnlyFactory(client.factory(), provider_name="pool"),
        evict=client.evict,
        resident_bytes=client.resident_bytes,
        pin=client.verify_pinned,
    )


def _backend(args: argparse.Namespace) -> Backend:
    """Build the fake, Ollama or pool backend; performs no I/O."""
    if _provider(args) == "pool":
        return _pool_backend(args)
    if args.mode == "fake":
        return Backend(
            factory=LocalOnlyFactory(fake_factory, provider_name="fake"),
            evict=lambda: None,
            resident_bytes=lambda: None,
        )
    client = BenchOllamaClient(
        args.ollama_url,
        args.model,
        num_ctx=args.num_ctx,
        num_predict=args.num_predict,
    )
    return Backend(
        factory=LocalOnlyFactory(client.factory(), provider_name="ollama"),
        evict=client.evict,
        resident_bytes=client.resident_bytes,
        pin=client.verify_digest,
    )


def _workload(args: argparse.Namespace) -> Workload:
    """Build the workload from the sweep flags."""
    return Workload(
        seed=args.seed,
        entries=args.entries,
        words_per_entry=args.words_per_entry,
        query_words=args.query_words,
        cold_trials=args.cold_trials,
        warm_trials=args.warm_trials,
        context_sizes=args.context_sizes,
        concurrency_levels=args.concurrency,
        idle_cycles=args.idle_cycles,
        idle_seconds=args.idle_seconds,
    )


def _run_reflect(args: argparse.Namespace) -> str:
    """Run the sweeps and write the report; return the summary line."""
    store = args.model_store_path
    if store is not None and not store.is_dir():
        msg = "--model-store-path must be an existing directory"
        raise _RefusalError(msg)
    metadata = _metadata(args)
    plan = BenchPlan(
        metadata=metadata, workload=_workload(args), backend=_backend(args)
    )
    with tempfile.TemporaryDirectory(prefix="creek-bench-") as scratch:
        report = run_bench(
            plan,
            Path(scratch) / _CORPUS_DIR,
            cpu_kind=args.cpu_kind,
            model_store=store,
        )
    write_report(report, args.out)
    return f"verdict={report.verdict.value} report={args.out}"


def _allowance(args: argparse.Namespace) -> AllowanceUse | None:
    """Build the allowance from its three flags, all or none."""
    values = (args.allowance, args.seconds_per_reflection, args.linger_seconds)
    if all(value is None for value in values):
        return None
    if any(value is None for value in values):
        msg = f"{', '.join(_ALLOWANCE_FLAGS)} must be given together"
        raise _RefusalError(msg)
    return AllowanceUse(
        reflections_per_month=args.allowance,
        seconds_per_reflection=args.seconds_per_reflection,
        linger_seconds=args.linger_seconds,
    )


def _allocation(args: argparse.Namespace) -> Allocation:
    """Build the allocation from the Fly defaults plus any override flags."""
    overrides = {
        "cpu_kind": args.cpu_kind,
        "cpus": args.cpus,
        "memory_mb": args.memory_mb,
        "rootfs_gb": args.rootfs_gb,
        "volume_gb": args.volume_gb,
    }
    return Allocation.from_fly_defaults(
        {name: value for name, value in overrides.items() if value is not None}
    )


def _run_cost(args: argparse.Namespace) -> str:
    """Model the cost and write the estimate; return the summary line."""
    metered = _metered_requested(args)
    allowance = None if metered else _allowance(args)
    sheet = load_price_sheet(args.price_file, today=args.today or date.today())
    if metered:
        return _write_metered(args, sheet)
    estimate = cost_bands(
        sheet,
        _allocation(args),
        DutyBand(low=args.duty_low, high=args.duty_high),
        allowance=allowance,
    )
    args.out.write_text(estimate.model_dump_json(indent=2) + "\n", encoding="utf-8")
    return (
        f"kind={estimate.kind} low_usd={estimate.low_usd} "
        f"high_usd={estimate.high_usd} report={args.out}"
    )


def _metered_requested(args: argparse.Namespace) -> bool:
    """Return whether the metered estimate was asked for, all flags or none.

    A half-given pair is refused first, as itself: the operator did ask for
    the metered shape, so blaming a metered-only flag would misname the fault.

    Raises:
        _RefusalError: When only one of the metered pair was given, or a flag
            was given that the requested shape would ignore.
    """
    given = [value is not None for value in (args.metered_model, args.token_report)]
    if any(given) and not all(given):
        msg = f"{', '.join(_METERED_FLAGS)} must be given together"
        raise _RefusalError(msg)
    if all(given):
        _refuse_machine_month_flags(args)
        return True
    for attribute, flag, default in _METERED_ONLY_FLAGS:
        if getattr(args, attribute) != default:
            msg = f"{flag} applies only with {', '.join(_METERED_FLAGS)}"
            raise _RefusalError(msg)
    return False


def _refuse_machine_month_flags(args: argparse.Namespace) -> None:
    """Refuse a Machine-month flag beside the metered pair, naming both.

    Raises:
        _RefusalError: Naming the first such flag, and the metered flag that
            replaces it when there is one.
    """
    for attribute, flag, default, replacement in _MACHINE_MONTH_ONLY_FLAGS:
        if getattr(args, attribute) != default:
            hint = f"; use {replacement}" if replacement else ""
            msg = f"{flag} does not apply with {', '.join(_METERED_FLAGS)}{hint}"
            raise _RefusalError(msg)


def _write_metered(args: argparse.Namespace, sheet: PriceSheet) -> str:
    """Price the metered pool from the report's measured block and write it.

    The report is read for one field — its token block — and nothing else: a
    cost figure must cite a measurement rather than restate an assumption.
    """
    estimate = metered_estimate(
        sheet,
        model_id=args.metered_model,
        currency=args.metered_currency,
        tokens=load_report(args.token_report).tokens_per_reflection,
        monthly_reflection_cap=args.monthly_cap,
        input_tokens_spent=args.tokens_spent_input,
        output_tokens_spent=args.tokens_spent_output,
    )
    args.out.write_text(estimate.model_dump_json(indent=2) + "\n", encoding="utf-8")
    per_1000 = ", ".join(
        f"{one.reflections_per_month}/mo={one.cost_per_1000_reflections}"
        for one in estimate.per_volume
    )
    return (
        f"kind={estimate.kind} shape={estimate.shape} "
        f"basis={estimate.token_basis.value} currency={estimate.currency} "
        f"per_1000[{per_1000}] "
        f"per_account_month={estimate.cost_per_account_month} "
        f"report={args.out}"
    )


def pipeline_stage_runner(cpu_limit_seconds: int | None) -> StageRunner:
    """Return the runner ``pipeline`` measures each stage with.

    A fresh interpreter per stage, so each peak RSS is the stage's own.
    Module-level so a test can swap in the in-process runner.

    Args:
        cpu_limit_seconds: CPU a stage may use before it is stopped, or
            ``None``.

    Returns:
        The stage runner.
    """
    return FreshProcessRunner(cpu_limit_seconds=cpu_limit_seconds)


def _pipeline_facts(args: argparse.Namespace) -> RunFacts:
    """Validate every ``pipeline`` flag before anything is built.

    The workload is validated on its own first, so a refusal names the flag's
    own field (``dims``), not the section holding it.
    """
    workload = PipelineWorkload(
        fragments=args.fragments,
        dims=args.dims,
        shape=args.shape,
        words=args.words,
        seed=args.seed,
        cluster_size=args.cluster_size,
    )
    return RunFacts(
        workload=workload,
        duty_cycle=args.duty,
        stage_cpu_limit_seconds=args.stage_cpu_limit,
        git_sha=args.git_sha,
    )


def _run_pipeline(args: argparse.Namespace) -> str:
    """Measure the pipeline, write the report; return the summary line.

    Raises:
        _EnvelopeBreachError: When ``--envelope`` was given and the run fell
            outside it; the report is written first.
    """
    facts = _pipeline_facts(args)
    envelope = Envelope(
        max_stage_peak_rss_mb=args.max_stage_rss_mb,
        max_first_pass_cpu_seconds=args.max_first_pass_cpu_seconds,
    )
    report = run_pipeline_bench(
        facts,
        envelope=envelope,
        runner=pipeline_stage_runner(facts.stage_cpu_limit_seconds),
    )
    write_pipeline_report(report, args.out)
    passes = report.passes
    line = (
        f"first_pass_cpu_s={passes.first.cpu_seconds:.1f} "
        f"first_pass_peak_rss_mb={passes.first.peak_rss_mb:.0f} "
        f"unchanged_pass_cpu_s={passes.unchanged.cpu_seconds:.1f} "
        f"within_envelope={str(report.envelope.within).lower()} "
        f"report={args.out}"
    )
    if args.envelope and not report.envelope.within:
        raise _EnvelopeBreachError(line, report.envelope.breaches)
    return line


class _EnvelopeBreachError(Exception):
    """A ``pipeline --envelope`` run that finished outside the envelope.

    Attributes:
        line: The run's summary line.
        breaches: One content-free line per breach.
    """

    def __init__(self, line: str, breaches: tuple[str, ...]) -> None:
        """Record the summary line and the breaches."""
        super().__init__(line)
        self.line = line
        self.breaches = breaches


def _refusal_text(exc: ValueError) -> str:
    """Name what was refused without echoing any supplied value."""
    if isinstance(exc, ValidationError):
        fields = sorted({str(err["loc"][0]) for err in exc.errors() if err["loc"]})
        return f"invalid value for: {', '.join(fields) or 'arguments'}"
    return str(exc)


def main(argv: Sequence[str] | None = None) -> int:
    """Run the harness CLI and return its exit code."""
    args = _parser().parse_args(argv)
    command = {
        "reflect": _run_reflect,
        "cost": _run_cost,
        "eval": run_eval_command,
        "letters": run_letters_command,
        "sorting": run_sorting_command,
        "pipeline": _run_pipeline,
    }[args.command]
    try:
        line = command(args)
    except _EnvelopeBreachError as breach:
        print(breach.line)
        for text in breach.breaches:
            print(f"envelope: {text}", file=sys.stderr)
        return EXIT_OUTSIDE_ENVELOPE
    except ValueError as exc:
        print(f"refused: {_refusal_text(exc)}", file=sys.stderr)
        return EXIT_REFUSED
    except _FAILURES as exc:
        print(f"failed: {type(exc).__name__}", file=sys.stderr)
        return EXIT_FAILED
    print(line)
    return EXIT_OK
