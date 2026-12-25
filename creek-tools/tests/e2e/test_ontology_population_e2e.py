"""Every ontology folder fills from a dummy corpus, or says why it has no writer.

Epic #2120's promise, proven end to end (#2125): an empty folder in a vault
means "nothing matched yet", never "a stage quietly did nothing". The lane
boots the real ``/v1`` app over a vault ``creek init`` scaffolded, uploads the
corpus in :mod:`tests.e2e.ontology_corpus` through ``POST /v1/uploads``, runs
classification and every linker stage over ``/v1``, then runs each remaining
writer subsystem through the surface a **managed vault** has (#2185): a ``/v1``
route, or an MCP tool on the ``/mcp`` mount the same app serves. A managed vault
has no operator shell, so the ``creek`` CLI never credits a folder here. It
then fails unless:

* every writer named in :data:`creek.vault.folder_writers.ONTOLOGY_FOLDERS` has
  a managed stage here — a new writer cannot be registered without being
  proven — or every folder it writes is a registered known gap;
* every folder registered to a writer gained a note **during that writer's own
  managed stage** — not merely by the end, so a folder another subsystem
  happens to fill cannot hide a registered writer that never writes it, and a
  folder only a CLI stage fills is reported as "only the CLI writes it";
* ``04-Praxis`` is the model's: every page there is stamped ``derived_by:
  model``, and the corpus's decoy — a note written to trip the deleted regex
  table, which the canned model calls ``potential: none`` — becomes no page;
* ``07-Voice`` is the model's: every profile was judged, and every register
  summary and rhetorical-pattern note is stamped ``derived_by: model``;
* ``GET /v1/pipeline/status`` agrees: each written folder non-empty, each
  writerless folder carrying its registered reason, every count equal to an
  independent walk of the disk; and
* every uploaded document's stage trail shows every pass ran ``ok`` — a link
  pass that detected a page and failed to write it records ``partial`` (#2125),
  so a skipped materialisation is a failure here, not a log line.

**Hermetic and deterministic.** No network, no key, no model download. What
cannot run on a bare host is replaced at its narrowest seam, and the real
writer behind it still runs:

* the sentence-transformer, by an encoder that maps a title to a fixed vector
  per topic (the technique of ``test_full_pipeline_linking.py``);
* the ``tesseract`` binary, by an OCR engine that returns fixed text, so the
  real :class:`~creek.ingest.images.ImageIngestor` files the image;
* every model: the classifier by canned verdict YAML keyed by title, the
  cluster namer and the voice, decision and paradox judges by
  :class:`~tests.canned_model.CannedNamer`, and the compile synthesis, the
  compost verifier's provider and the draft model by fixed completions, so
  prompt building, parsing and the page writes are production code.

The ``embeddings`` link job is not polled: the next synchronous link pass is
ordered behind the caller's own job (#2132), so by the time it returns the job
is terminal, and the lane asserts so. The classification and voice jobs are
read until terminal under a fixed deadline
(:func:`tests.v1_api_support.await_job`).

**Known gaps are an exact set.** :data:`_CLI_ONLY` names each folder that only
the CLI fills today, with why; the lane prints it on every run, fails when a
CLI stage fills a folder missing from it, and fails when a listed folder starts
filling through ``/v1`` or ``/mcp``, so no entry outlives its fix.
"""

from __future__ import annotations

import base64
import os
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

import frontmatter
import numpy as np
import pytest
from starlette.testclient import TestClient
from typer.testing import CliRunner

import creek.ingest.images as images_module
from creek.cli import app as cli_app
from creek.ingest.images import OcrResult
from creek.link import embeddings as embeddings_module
from creek.vault.folder_writers import ONTOLOGY_FOLDERS
from creek.vault.links import extract_wikilinks
from creek_mcp import server as server_mod
from creek_mcp.api.models import PipelineStage
from tests.canned_model import (
    CannedProvider,
    install_canned_namer,
    install_canned_provider,
)
from tests.e2e import ontology_corpus as corpus
from tests.mcp_http_support import open_session, rpc
from tests.v1_api_support import (
    LINKS_PATH,
    PIPELINE_STATUS_PATH,
    UPLOAD_PATH,
    await_job,
    build_app,
    classify_over_v1,
    headers,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Sequence

pytestmark = [pytest.mark.e2e]

_CEILING: Final[str] = "personal"
"""The ceiling every ``/v1`` call declares, and the tier every upload files at."""

_HTTP_OK: Final[int] = 200
_HTTP_ACCEPTED: Final[int] = 202

_SKIPPED_PREFIXES: Final[tuple[str, ...]] = (".", "_")
"""Entries the status route does not count as notes (indexes, scaffold docs)."""

_TOPIC_VECTOR: Final[list[float]] = [1.0, 0.0, 0.0]
"""The one vector every topic title embeds to: distance 0 inside the topic."""

_OTHER_VECTOR: Final[list[float]] = [0.0, 0.0, 1.0]
"""Every other title's vector: distance 1 from the topic, so nothing merges."""

_OCR_TEXT: Final[str] = "Whiteboard: garden beds, paths and the shed."
"""What the lane's OCR engine reads off any image."""

_COMPILE_TARGET: Final[str] = "frequency-f5"
"""The ``06-Frequencies`` index page the compile stage writes."""

_KNOWN_UNFILLED: Final[dict[str, str]] = {}
"""Folders whose registered writer exists but cannot be reached from any surface.

Each entry is a real defect, recorded rather than hidden: the lane still checks
the folder, and fails the moment it fills, so the entry cannot outlive the fix.
"""

_NO_MANAGED_COMPOST: Final[str] = (
    "only `creek compost scan` runs the compost scan; no /v1 route or MCP tool "
    "does, so a managed vault never fills it. Exposing it is a new MCP tool or "
    "/v1 route, which is a contract change, and its dormant-thread and "
    "silent-project candidates are filed by rule, not by a model (#2241)"
)

_CLI_ONLY: Final[dict[str, str]] = {
    "10-Liminal/Compost": _NO_MANAGED_COMPOST,
    "10-Liminal/Compost/Review": _NO_MANAGED_COMPOST,
    "10-Liminal/Compost/intimate-stubs": (
        "the save divert of an intimate body runs only at a ceiling above "
        "personal, which no remote /v1 or /mcp caller may declare"
    ),
    "10-Liminal/Orphaned": (
        "only a directory re-ingest (`creek ingest`) tombs a unit it no longer "
        "sees; a managed vault receives no whole pass to diff and withdraws a "
        "unit by erasing it, so tombing stays off the managed surface by "
        "decision (docs/architecture/ADR/0020)"
    ),
}
"""Folders only a CLI stage fills today, each with why (#2185, #2241).

An exact set: a CLI stage filling a folder not listed here fails the lane, and
a listed folder filling through ``/v1`` or ``/mcp`` fails it too, until its
entry is removed. Printed on every run.
"""


class _Surface(StrEnum):
    """How a stage reaches its writer."""

    V1 = "/v1"
    MCP = "/mcp"
    CLI = "cli"


_MANAGED: Final[frozenset[_Surface]] = frozenset({_Surface.V1, _Surface.MCP})
"""The surfaces a managed vault has: no operator shell, so no CLI."""


class _TopicEncoder:
    """A sentence-transformer stand-in: one fixed vector per fixture topic."""

    def encode(self, sentences: str | list[str], **_kwargs: object) -> np.ndarray:
        """Return the topic vector for each title.

        Args:
            sentences: One title or a batch; titles are all the linker embeds.
            **_kwargs: Batch size and progress flags, unread.

        Returns:
            A float32 array, one row per title.
        """
        if isinstance(sentences, str):
            return np.array(_vector(sentences), dtype=np.float32)
        return np.array([_vector(text) for text in sentences], dtype=np.float32)


def _vector(text: str) -> list[float]:
    """Return the fixed vector for *text*'s topic."""
    return _TOPIC_VECTOR if corpus.TOPIC_KEYWORD in text.lower() else _OTHER_VECTOR


class _FixedOcrEngine:
    """An OCR backend that reads the same sentence off every image."""

    def __init__(self, language: str = "eng") -> None:
        """Accept the language the production engine is built with.

        Args:
            language: Unused; present for constructor parity.
        """
        self.language = language

    def is_available(self) -> bool:
        """Report the backend usable."""
        return True

    def extract_text(self, image_path: Path) -> OcrResult:
        """Return the fixed reading for *image_path*."""
        del image_path
        return OcrResult(text=_OCR_TEXT, confidence=0.95)

    def extract_pdf_pages(self, pdf_path: Path) -> list[OcrResult]:
        """Return no pages: the corpus holds no scanned PDF."""
        del pdf_path
        return []


@dataclass(frozen=True)
class _Completion:
    """A provider response: the only attribute the compost verifier reads."""

    text: str


class _VerdictProvider:
    """A compost-verifier provider that settles only the abandoned project."""

    available: bool = True

    def complete(self, prompt: str, **_kwargs: object) -> _Completion:
        """Return a verdict in the shape the verifier asks for.

        Args:
            prompt: The verifier's prompt, which quotes the fragment's title.
            **_kwargs: Provider options, unread.

        Returns:
            An answer that settles :data:`corpus.COMPOST_TITLE` as given up,
            and one that points both ways otherwise — so both the canonical
            folder and the review queue receive a note.
        """
        going_back = "no" if corpus.COMPOST_TITLE in prompt else "yes"
        return _Completion(
            '{"plan": "a project", "happened": "fixture verdict", "finished": "no", '
            f'"going_back": "{going_back}", "dropped": "yes"}}'
        )


@dataclass
class _Run:
    """Everything one lane run shares between its stages.

    Attributes:
        api: The client over the ``/v1`` app, ``/mcp`` mounted beside it.
        vault: The vault root.
        workdir: Scratch space outside the vault.
        today: The run's date; the corpus is dated against it.
        monkeypatch: For the per-stage model seams.
        uploaded: Fragment ids the uploads produced, by filename.
        mcp: The open MCP session's headers, once a stage opened one.
    """

    api: TestClient
    vault: Path
    workdir: Path
    today: date
    monkeypatch: pytest.MonkeyPatch
    uploaded: dict[str, str] = field(default_factory=dict)
    mcp: dict[str, str] | None = None

    def cli(self, *args: str) -> str:
        """Run one ``creek`` command against the vault and require success.

        Only a :data:`_Surface.CLI` stage calls this, and such a stage never
        credits a folder to its writer.

        Args:
            *args: The command and its options, without ``--vault``.

        Returns:
            The command's output.
        """
        result = CliRunner().invoke(cli_app, [*args, "--vault", str(self.vault)])
        assert result.exit_code == 0, (
            f"creek {' '.join(args)} exited {result.exit_code}\n{result.output}\n"
            f"{result.exception!r}"
        )
        return result.output

    def post(self, path: str, body: dict[str, Any], expected: int) -> dict[str, Any]:
        """POST *body* to *path* and require *expected*.

        Returns:
            The decoded response body.
        """
        response = self.api.post(path, json=body, headers=headers(ceiling=_CEILING))
        assert response.status_code == expected, f"{path}: {response.text}"
        decoded: dict[str, Any] = response.json()
        return decoded

    def tool(self, name: str, **arguments: Any) -> dict[str, Any]:
        """Call MCP tool *name* over ``/mcp`` at the lane's ceiling; require ok.

        Args:
            name: The tool.
            **arguments: Its arguments, beside ``privacy_tier_ceiling``.

        Returns:
            The tool's structured result.
        """
        if self.mcp is None:
            self.mcp = open_session(self.api)["headers"]
        arguments["privacy_tier_ceiling"] = _CEILING
        answer = rpc(
            self.api,
            self.mcp,
            "tools/call",
            {
                "name": name,
                "arguments": arguments,
            },
        )
        result: dict[str, Any] = answer.get("structuredContent") or {}
        assert result.get("status") == "ok", f"{name}: {answer}"
        return result


# --------------------------------------------------------------------------- #
# Stages: one per writer subsystem the registry names, in dependency order
# --------------------------------------------------------------------------- #


def _ingest(run: _Run) -> None:
    """Upload the corpus over ``POST /v1/uploads``."""
    for index, upload in enumerate(corpus.uploads(run.today)):
        response = run.api.post(
            UPLOAD_PATH,
            json={
                "filename": upload.filename,
                "content_base64": base64.b64encode(upload.content).decode("ascii"),
                "external_id": f"ontology-corpus:{index}",
                "tier": _CEILING,
            },
            headers=headers(ceiling=_CEILING),
        )
        assert response.status_code in {_HTTP_OK, _HTTP_ACCEPTED}, (
            f"{upload.filename}: {response.text}"
        )
        fragment_id = response.json().get("fragment_id")
        if fragment_id is not None:
            run.uploaded[upload.filename] = fragment_id


def _ingest_journal_cli(run: _Run) -> None:
    """Ingest a markdown journal twice through the CLI, a page deleted between.

    Only a directory ingest tombs a unit it no longer sees, and only ``creek
    ingest`` runs one, so ``10-Liminal/Orphaned`` is a :data:`_CLI_ONLY` gap.
    """
    journal = run.workdir / "journal"
    journal.mkdir()
    corpus.write_journal(journal, run.today)
    run.cli("ingest", "--type", "markdown", "--input", str(journal), "--yes")
    (journal / corpus.REMOVED_JOURNAL_PAGE).unlink()
    run.cli("ingest", "--type", "markdown", "--input", str(journal), "--yes")


_MODEL_VOICE: Final[str] = (
    "voice:\n  voice_register: analytical\n  confidence: settled\n"
)
"""The canned model's voice for every fragment: not an INTIMATE signal."""

_MODEL_PRAXIS_TYPES: Final[dict[str, str]] = {
    "Morning sit": "habit",
    "Manuscript": "commitment",
    "Reading": "insight",
}
"""The corpus's three practices and the type the canned model gives each.

One per ``04-Praxis`` folder (Daily, Seasonal, Situational), decided by the
model's ``praxis.type`` (#2186), not by the bodies' wording.
"""


def _canned_verdicts() -> dict[str, str]:
    """Return the canned model's extra YAML per fragment title.

    The three practices are ``explicit`` and typed; the decoy, whose body
    trips every signal the deleted regex table fired on, is ``none``.
    """
    verdicts = {
        title: f"{_MODEL_VOICE}praxis:\n  potential: explicit\n  type: {kind}\n"
        for title, kind in _MODEL_PRAXIS_TYPES.items()
    }
    verdicts[corpus.PRAXIS_DECOY_TITLE] = f"{_MODEL_VOICE}praxis:\n  potential: none\n"
    return verdicts


def _classify(run: _Run) -> None:
    """Classify over ``/v1`` with ``method: llm``; the praxis post-pass files pages.

    The canned model (:mod:`tests.canned_model`) stands in for the network
    call only: the real prompt, parser, praxis merge and
    ``write_praxis_pages`` run. Praxis is model-only since #2158, so the three
    practices are ``explicit``, and land in their folders, because the model
    says so, and the decoy lands nowhere because the model says it is not one.
    """
    provider = install_canned_provider(
        run.monkeypatch,
        CannedProvider(_canned_verdicts(), default_section=_MODEL_VOICE),
    )
    terminal = classify_over_v1(run.api, request_headers=headers(ceiling=_CEILING))
    assert terminal["state"] == "succeeded", terminal
    assert terminal["result"]["complete"] is True, terminal
    asked = f"Fragment title: {corpus.PRAXIS_DECOY_TITLE}"
    assert any(asked in prompt for prompt in provider.prompts), "decoy never judged"


def _link_eddies(run: _Run) -> None:
    """Run the ``embeddings`` job, then the ``eddies`` job, over ``/v1``.

    ``eddies`` is admitted behind the caller's own ``embeddings`` job (#2132),
    so that job is terminal when the second ``202`` returns; reading it once
    is the whole wait. ``eddies`` is itself a job from contract 0.55 (#2192).
    """
    job_id = run.post(LINKS_PATH, {"method": "embeddings"}, _HTTP_ACCEPTED)["job_id"]
    eddies = run.post(LINKS_PATH, {"method": "eddies"}, _HTTP_ACCEPTED)["job_id"]
    job = run.api.get(f"/v1/jobs/{job_id}", headers=headers(ceiling=_CEILING))
    assert job.json()["state"] == "succeeded", job.text
    _await_link_job(run, eddies)


def _link_threads(run: _Run) -> None:
    """Run the ``threads`` stage over ``/v1``, a durable job from 0.55 (#2192)."""
    _await_link_job(
        run, run.post(LINKS_PATH, {"method": "threads"}, _HTTP_ACCEPTED)["job_id"]
    )


def _await_link_job(run: _Run, job_id: str) -> None:
    """Require one accepted link job to end ``succeeded``."""
    terminal = await_job(run.api, job_id, headers(ceiling=_CEILING))
    assert terminal["state"] == "succeeded", terminal


def _voice_drafts(run: _Run) -> None:
    """Keep one AI-authored draft over ``PUT /v1/voice-drafts``."""
    response = run.api.put(
        "/v1/voice-drafts/ontology-corpus-draft",
        json={"content": "A kept AI draft about the strategy.", "tier": _CEILING},
        headers=headers(ceiling=_CEILING),
    )
    assert response.status_code == _HTTP_OK, response.text


def _report(kind: str) -> Callable[[_Run], None]:
    """Return a stage running MCP ``creek.report`` of *kind* over ``/mcp``."""

    def _stage(run: _Run) -> None:
        run.tool("creek.report", report_type=kind)

    return _stage


def _decisions(run: _Run) -> None:
    """Draft decisions over MCP, complete one as its owner would, and archive it.

    The first report files the model's candidates into ``Active``. The owner
    then advances one note's ``status:`` to ``enacted`` by editing it, which is
    how a decision's phase moves today, and the second report files that note
    into ``Archive`` (#2137).
    """
    run.tool("creek.report", report_type="decisions")
    note = min((run.vault / "08-Decisions" / "Active").glob("*.md"))
    post = frontmatter.load(str(note))
    post["status"] = "enacted"
    note.write_text(frontmatter.dumps(post), encoding="utf-8")
    run.tool("creek.report", report_type="decisions")


def _voice(run: _Run) -> None:
    """Rebuild the profiles and samples over ``/v1``, then the rhetoric over ``/mcp``.

    ``POST /v1/voice-profiles`` is the managed voice pass (#2153); the model
    ranks the samples and reads the profiles (#2161). Rhetorical patterns have
    no ``/v1`` route, so they come from MCP ``creek.report``.
    """
    sent = headers(ceiling=_CEILING)
    accepted = run.api.post("/v1/voice-profiles", headers=sent)
    assert accepted.status_code == _HTTP_ACCEPTED, accepted.text
    terminal = await_job(run.api, accepted.json()["job_id"], sent)
    assert terminal["state"] == "succeeded", terminal
    run.tool("creek.report", report_type="rhetorical-patterns")


def _wavelength(run: _Run) -> None:
    """Write the mode profiles and the phase map of the active topic week.

    The period is named explicitly — the ISO week of the newest topic note — so
    the map never depends on which weekday the lane happens to run.
    """
    run.tool("creek.report", report_type="mode-profiles")
    active = run.today - timedelta(days=corpus.THREAD_GROUP_AGES["active"])
    year, week, _ = active.isocalendar()
    run.tool("creek.report", report_type="wavelength", period=f"{year}-W{week:02d}")


def _save(run: _Run) -> None:
    """File an observation and an unnamed note back over MCP ``creek.save``."""
    body = corpus.OBSERVATION_FILE.read_text(encoding="utf-8")
    for target, title in (("observation", "Rising"), ("unnamed", "Nameless")):
        run.tool("creek.save", target=target, body=body, title=title, tier="open")


def _save_intimate_cli(run: _Run) -> None:
    """Divert an intimate body to the stubs; only the CLI may save above personal."""
    run.cli(
        "save",
        *("--target", "observation", "--body", str(corpus.OBSERVATION_FILE)),
        *("--title", "Private", "--tier", "intimate"),
    )


def _compost_cli(run: _Run) -> None:
    """Scan for compost with the verifier's provider replaced; CLI only."""
    with run.monkeypatch.context() as patch:
        patch.setattr(
            "creek.classify.llm.build_provider", lambda _cfg: _VerdictProvider()
        )
        run.cli("compost", "scan")


def _compile(run: _Run) -> None:
    """Roll a topic note up into the ``06-Frequencies`` index over MCP."""
    run.tool(
        "creek.compile",
        fragment_ids=[run.uploaded["strategy-active-0.md"]],
        target_kind="frequency_index",
        target_id=_COMPILE_TARGET,
        target_title="F5 index",
    )


def _draft(run: _Run) -> None:
    """Draft the top mined seed over MCP ``creek.draft``, its model replaced.

    The corpus's first mined seed comes from a thread, so this is also the
    lane's proof that a thread-first seed drafts through ``/mcp`` (#2240).
    The draft builder is resolved per call, so it is replaced here rather
    than when the server is built.
    """
    with run.monkeypatch.context() as patch:
        patch.setattr(
            server_mod,
            "_build_draft_llm",
            lambda *_a, **_k: lambda _prompt: "The plan has flow.",
        )
        run.tool("creek.draft")


def _compile_llm(source: str) -> Callable[..., Callable[[str], str]]:
    """Return a compile-LLM builder answering one claim citing *source*."""
    claims = (
        '{"claims": [{"id": "c1", "text": "The plan holds.", '
        f'"fragment_ids": ["{source}"]}}], "paradoxes": []}}'
    )
    return lambda *_a, **_k: lambda _prompt: claims


@dataclass(frozen=True)
class _Stage:
    """One stage of the lane.

    Attributes:
        name: The registry's writer name for a managed stage; ``cli:`` plus
            the writer for a CLI one, so it can never credit a folder.
        surface: How the stage reaches its writer.
        run: The stage body.
    """

    name: str
    surface: _Surface
    run: Callable[[_Run], None]


_STAGES: Final[tuple[_Stage, ...]] = (
    _Stage("ingest", _Surface.V1, _ingest),
    _Stage("cli:ingest", _Surface.CLI, _ingest_journal_cli),
    _Stage("classify.praxis", _Surface.V1, _classify),
    _Stage("link.eddies", _Surface.V1, _link_eddies),
    _Stage("link.threads", _Surface.V1, _link_threads),
    _Stage("voice-drafts", _Surface.V1, _voice_drafts),
    _Stage("generate.decisions", _Surface.MCP, _decisions),
    _Stage("generate.voice", _Surface.V1, _voice),
    _Stage("generate.lexicon", _Surface.MCP, _report("lexicon")),
    _Stage("generate.wavelength", _Surface.MCP, _wavelength),
    _Stage("generate.paradox", _Surface.MCP, _report("paradox")),
    _Stage("generate.synchronicity", _Surface.MCP, _report("synchronicity")),
    _Stage("save", _Surface.MCP, _save),
    _Stage("cli:save", _Surface.CLI, _save_intimate_cli),
    _Stage("generate.unnamed", _Surface.MCP, _report("unnamed")),
    _Stage("cli:generate.compost", _Surface.CLI, _compost_cli),
    _Stage("compile", _Surface.MCP, _compile),
    _Stage("draft", _Surface.MCP, _draft),
)
"""Every writer subsystem, named as the registry names it, in dependency order."""


# --------------------------------------------------------------------------- #
# Measurement
# --------------------------------------------------------------------------- #


def _owner(relative: str, registered: frozenset[str]) -> str | None:
    """Return the deepest registered folder holding *relative*, if any."""
    candidate = Path(relative)
    while candidate.parts:
        if candidate.as_posix() in registered:
            return candidate.as_posix()
        candidate = candidate.parent
    return None


def _note_counts(vault: Path) -> dict[str, int]:
    """Count notes per registered folder by walking the disk, uncached.

    Mirrors the status route's attribution rule — a ``.md`` file counts toward
    the deepest registered folder holding it; ``.``/``_`` entries and symlinks
    are not notes — but shares none of its code or its mtime cache, so the
    final comparison checks the route rather than restating it.

    Args:
        vault: The vault root.

    Returns:
        Every registered folder's note count.
    """
    registered = frozenset(folder.path for folder in ONTOLOGY_FOLDERS)
    counts = dict.fromkeys(registered, 0)
    for directory, subdirs, files in os.walk(vault):
        subdirs[:] = [
            name for name in subdirs if not name.startswith(_SKIPPED_PREFIXES)
        ]
        owner = _owner(Path(directory).relative_to(vault).as_posix(), registered)
        if owner is None:
            continue
        counts[owner] += sum(
            1
            for name in files
            if name.endswith(".md")
            and not name.startswith(_SKIPPED_PREFIXES)
            and not (Path(directory) / name).is_symlink()
        )
    return counts


def _run_stages(run: _Run) -> dict[str, dict[str, int]]:
    """Run every stage, recording which folders each one added notes to.

    Returns:
        Stage name to ``{folder: notes added}`` for each folder that grew.
    """
    growth: dict[str, dict[str, int]] = {}
    before = _note_counts(run.vault)
    for stage in _STAGES:
        stage.run(run)
        after = _note_counts(run.vault)
        growth[stage.name] = {
            path: after[path] - before[path]
            for path in after
            if after[path] > before[path]
        }
        before = after
    return growth


def _stage_problems(growth: dict[str, dict[str, int]]) -> list[str]:
    """Name every writer no managed stage proves, and every folder it misses.

    A folder counts as filled only during its own writer's managed stage. One
    only a CLI stage fills is a failure unless :data:`_CLI_ONLY` lists it, and a
    listed one that fills through a managed stage is a failure too.
    """
    managed = {stage.name for stage in _STAGES if stage.surface in _MANAGED}
    problems = [
        f"stage {stage.name!r} is a CLI stage named as a writer"
        for stage in _STAGES
        if stage.surface not in _MANAGED and not stage.name.startswith("cli:")
    ]
    for folder in ONTOLOGY_FOLDERS:
        if folder.writer is None:
            continue
        filled_by = sorted(name for name, grew in growth.items() if folder.path in grew)
        problem = _folder_problem(
            folder.path, folder.writer, filled_by, managed, growth
        )
        if problem is not None:
            problems.append(problem)
    return problems


def _folder_problem(
    path: str,
    writer: str,
    filled_by: list[str],
    managed: set[str],
    growth: dict[str, dict[str, int]],
) -> str | None:
    """Return what is wrong with one written folder, or ``None``."""
    by_managed = [name for name in filled_by if name in managed]
    if path in _CLI_ONLY or path in _KNOWN_UNFILLED:
        registry = "_CLI_ONLY" if path in _CLI_ONLY else "_KNOWN_UNFILLED"
        if by_managed:
            return f"{path}: now fills via {by_managed}; remove it from {registry}"
        if path in _KNOWN_UNFILLED and filled_by:
            return f"{path}: now fills (during {filled_by}); remove it from {registry}"
        if path in _CLI_ONLY and not filled_by:
            return f"{path}: in _CLI_ONLY but no stage filled it"
        return None
    if writer in managed and path in growth[writer]:
        return None
    if filled_by and not by_managed:
        return f"{path}: only the CLI writes it; a managed vault never fills it"
    if writer not in managed:
        return f"{path}: writer {writer!r} has no managed stage in this lane"
    return (
        f"{path}: registered to {writer!r}, whose stage added no note "
        f"(notes arrived during: {filled_by or 'no stage'})"
    )


def _praxis_problems(vault: Path, decoy_id: str | None) -> list[str]:
    """Require every ``04-Praxis`` page to be the model's, and none the decoy's."""
    problems = [] if decoy_id else ["the praxis decoy produced no fragment"]
    for page in sorted((vault / "04-Praxis").rglob("*.md")):
        meta = frontmatter.load(str(page)).metadata
        name = page.relative_to(vault).as_posix()
        if meta.get("derived_by") != "model":
            problems.append(f"{name}: not stamped derived_by: model")
        if decoy_id is not None and decoy_id in (meta.get("derived_from") or []):
            problems.append(f"{name}: derived from the praxis decoy")
    return problems


def _voice_problems(vault: Path) -> list[str]:
    """Require every ``07-Voice`` profile judged, every summary and note stamped."""
    voice = vault / "07-Voice"
    problems = [
        f"{p.name}: profile not judged by a model"
        for p in sorted(voice.glob("*-profile.md"))
        if frontmatter.load(str(p)).metadata.get("judged") is not True
    ]
    stamped = [
        *sorted((voice / "Register-Samples").glob("*/_Summary.md")),
        *sorted((voice / "Rhetorical-Patterns").glob("*.md")),
    ]
    problems.extend(
        f"{p.relative_to(vault).as_posix()}: not stamped derived_by: model"
        for p in stamped
        if frontmatter.load(str(p)).metadata.get("derived_by") != "model"
    )
    if not stamped:
        problems.append("07-Voice: no register summary or rhetorical note written")
    return problems


def _link_problems(vault: Path) -> list[str]:
    """Return each link that Obsidian would answer with a new empty note (#2455).

    Obsidian opens a file by its name, never by its ``title`` or ``aliases``,
    so this asks nothing of Creek's own link index, which reads both. A
    picture's embed is left out: whether the vault keeps the picture is
    undecided (#2436).

    Args:
        vault: The populated vault.

    Returns:
        One line per link that names no file.
    """
    pages = list(vault.rglob("*.md"))
    names = {page.stem.casefold() for page in pages}
    return [
        f"{page.relative_to(vault)} links to [[{target}]], which is no file's name"
        for page in pages
        for target in extract_wikilinks(page.read_text(encoding="utf-8"))
        if target.casefold() not in names and "." not in target
    ]


def _status_problems(status: dict[str, Any], counts: dict[str, int]) -> list[str]:
    """Check ``GET /v1/pipeline/status``'s folders against the registry and disk."""
    rows = {row["path"]: row for row in status["folders"]}
    problems = []
    for folder in ONTOLOGY_FOLDERS:
        row = rows.pop(folder.path, None)
        if row is None:
            problems.append(f"{folder.path}: missing from the status route")
            continue
        if row["count"] != counts[folder.path]:
            problems.append(
                f"{folder.path}: route counts {row['count']}, disk holds "
                f"{counts[folder.path]}"
            )
        reason = None if folder.reason is None else folder.reason.value
        if (row["writer"], row["writer_reason"]) != (folder.writer, reason):
            problems.append(
                f"{folder.path}: route says {row['writer']!r}/{row['writer_reason']!r}"
            )
        if folder.writer and not row["count"] and folder.path not in _KNOWN_UNFILLED:
            problems.append(f"{folder.path}: 0 notes, but {folder.writer!r} writes it")
    problems.extend(f"{path}: served but not registered" for path in rows)
    return problems


def _document_problems(
    documents: Sequence[dict[str, Any]], uploaded: Iterable[str]
) -> list[str]:
    """Require every upload listed, its trail showing every stage, each ``ok``."""
    listed = {document["filename"] for document in documents}
    problems = [
        f"{name}: uploaded, but not listed by the status route"
        for name in sorted(set(uploaded) - listed)
    ]
    every_stage = {stage.value for stage in PipelineStage}
    for document in documents:
        outcomes = {record["stage"]: record["outcome"] for record in document["stages"]}
        missing = sorted(every_stage - set(outcomes))
        degraded = {stage: out for stage, out in outcomes.items() if out != "ok"}
        if missing or degraded:
            problems.append(
                f"{document['filename']}: missing stages {missing}, not ok {degraded}"
            )
    return problems


# --------------------------------------------------------------------------- #
# The lane
# --------------------------------------------------------------------------- #


def _scaffold(tmp_path: Path) -> Path:
    """Scaffold a vault with ``creek init`` and require it to hold no note."""
    vault = tmp_path / "vault"
    result = CliRunner().invoke(cli_app, ["init", "--vault", str(vault)])
    assert result.exit_code == 0, result.output
    assert not any(_note_counts(vault).values()), "a fresh vault already holds notes"
    return vault


def test_every_ontology_folder_is_populated_or_writerless(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Run every writer over the dummy corpus; every folder fills or says why not."""
    monkeypatch.setattr(
        embeddings_module, "_load_sentence_transformer", lambda *_a: _TopicEncoder()
    )
    # The registry, not the class: an upload builds the engine the vault's own
    # ``ocr`` settings name (#2406).
    monkeypatch.setitem(images_module.OCR_ENGINES, "pytesseract", _FixedOcrEngine)
    # Eddy and thread pages are named by a model since #2159; without one the
    # link stages would be ``partial`` with every page a ``needs-name`` stub.
    namer = install_canned_namer(monkeypatch)
    vault = _scaffold(tmp_path)
    workdir = tmp_path / "work"
    workdir.mkdir()

    # The compile builder is bound when the MCP server is built, so it is
    # replaced first; its one claim cites the first active topic note, whose
    # id is known only after upload, so the builder reads it then.
    run_holder: list[_Run] = []
    monkeypatch.setattr(
        server_mod,
        "_build_compile_llm",
        lambda *a, **k: _compile_llm(run_holder[0].uploaded["strategy-active-0.md"])(
            *a, **k
        ),
    )
    with TestClient(build_app(vault_path=vault)) as api:
        run = _Run(api, vault, workdir, datetime.now(UTC).date(), monkeypatch)
        run_holder.append(run)
        growth = _run_stages(run)
        response = api.get(PIPELINE_STATUS_PATH, headers=headers(ceiling=_CEILING))

    assert response.status_code == _HTTP_OK, response.text
    status = response.json()
    problems = [
        *_stage_problems(growth),
        *_status_problems(status, _note_counts(vault)),
        *_document_problems(status["documents"], run.uploaded),
        *_praxis_problems(vault, run.uploaded.get(corpus.PRAXIS_DECOY_FILE)),
        *_voice_problems(vault),
        *_link_problems(vault),
    ]
    print(  # The run names every known gap, every time (#2185).
        "known failing on a managed vault:",
        *(f"  {path}: {why}" for path, why in sorted(_CLI_ONLY.items())),
        sep="\n",
    )
    if status["documents_withheld"]:
        problems.append(f"documents_withheld is {status['documents_withheld']}")
    assert not problems, "\n  ".join(["ontology population failed:", *problems])
    assert namer.prompts, "no eddy or thread page was named by the model"
