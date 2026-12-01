"""Semantic check: report the paradoxes a model has recorded.

Lint **never** resolves paradoxes, and since #2160 it does not detect them
either: a contradiction is a model's judgment, made by ``creek report --type
paradox`` (:func:`creek.generate.paradox.generate_paradoxes`) over the cached
embeddings. Lint used to run the four keyword and label rules that judgment
replaced; it now lists the pairs recorded in ``10-Liminal/Paradoxes/``, read
header-only, so it costs no model call and guesses nothing.

FEAT-025's ``lint.paradox_cross_level`` knob still lives in the lint config
section and is read here, so a config that cannot load still fails this
check loudly; the report applies it when it picks candidate pairs.
"""

from __future__ import annotations

from datetime import datetime  # noqa: TC003  # used at runtime as a parameter type
from pathlib import Path  # noqa: TC003  # plain stdlib import; no lazy benefit

from creek.config import load_config
from creek.generate.paradox import recorded_paradox_pairs
from creek.lint._result import CheckResult


def resolve_cross_level(vault_path: Path) -> bool:
    """Read the FEAT-025 ``lint.paradox_cross_level`` knob, defaulting to False.

    Looks for ``00-Creek-Meta/creek_config.yaml`` inside *vault_path* —
    the same canonical location ``creek init`` writes. A missing file
    is silently treated as "use defaults"; config-load errors propagate
    so an operator notices a malformed YAML rather than silently
    getting the wrong policy. ``CREEK_CONFIG`` is not consulted.

    Public so the ``creek.lint`` MCP tool can read it ahead of the run and
    refuse a config that cannot load by type name (#2096); the ``creek lint``
    CLI keeps the propagation described above.
    """
    config_path = vault_path / "00-Creek-Meta" / "creek_config.yaml"
    config = load_config(config_path, warn_on_missing=False)
    return config.lint.paradox_cross_level


def run(vault_path: Path, *, since: datetime | None = None) -> CheckResult:
    """List the contradiction pairs recorded, without resolving any of them.

    Reads ``lint.paradox_cross_level`` from the vault's ``creek_config.yaml``
    first, so a broken config fails here as it always has.
    """
    del since  # the recorded notes carry no incremental cursor
    resolve_cross_level(vault_path)
    pairs = recorded_paradox_pairs(vault_path)
    findings = [
        f"- `{first}` ↔ `{second}` (recorded in `10-Liminal/Paradoxes/`)"
        for first, second in pairs
    ]
    summary = (
        f"{len(pairs)} paradox(es) recorded in `10-Liminal/Paradoxes/` "
        "by `creek report --type paradox` (never resolved)"
    )
    return CheckResult(name="paradox", summary=summary, findings=findings)
