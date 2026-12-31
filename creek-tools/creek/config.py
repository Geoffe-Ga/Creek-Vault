"""Creek configuration module — loads creek_config.yaml to Pydantic Settings models.

Provides typed configuration for every subsystem in the Creek pipeline:
LLM, embeddings, OCR, linking, classification, redaction, Google Drive,
and source paths. Configuration values are loaded from a YAML file and
can be overridden by environment variables prefixed with ``CREEK_``.

API keys (e.g. ``ANTHROPIC_API_KEY``) are **never** stored in the YAML
file — they must come from environment variables.
"""

import logging
import math
import os
import re
from contextlib import suppress
from functools import cached_property
from pathlib import Path
from typing import TYPE_CHECKING, Final, Literal, Self, TypeAlias

import yaml
from pydantic import (
    BaseModel,
    Field,
    ValidationInfo,
    field_validator,
    model_validator,
)
from pydantic_settings import BaseSettings, SettingsConfigDict

if TYPE_CHECKING:
    from collections.abc import Iterator

    from creek.classify.llm.router import ModelRouter

logger = logging.getLogger(__name__)

PrivacyTierName = Literal["open", "personal", "intimate", "unclassified"]
"""Hand-maintained mirror of :class:`creek.models.PrivacyTier`'s values.

This module **cannot** import :mod:`creek.models` at any position: that module
imports back into this one at the bottom of the file (the ``# noqa: E402``
import at ``creek/models.py:1153``, which reaches
``creek/generate/ai_style/model.py:20`` and its
``from creek.config import AIStyleCategory``), so a module-level
``from creek.models import PrivacyTier`` here resolves against a partially
initialised ``creek.config`` and dies with ``ImportError``. A
``TYPE_CHECKING`` import does not help either: a Pydantic field's *default
value* needs a real object at class-creation time.

The mirror is therefore a duplicate by necessity, and it is pinned equal to the
enum by ``tests/test_config.py::TestAuthorMaxReproducedTier::
test_the_literal_mirrors_every_privacy_tier`` — the only thing standing between
a fifth tier added to the enum and an operator whose configured value is
silently rejected. The same reasoning (and the same shape) as
:data:`AIStyleCategory` below.
"""

CONFIG_PATH_ENV_VAR = "CREEK_CONFIG"
"""Environment variable that, when set, supplies the default config path.

Honoured by :func:`load_config` when no explicit ``config_path``
argument is given. Subprocess-friendly: any spawned process inherits
the variable, so callers (e.g. CrawDad spawning ``creek-tools-mcp``)
can keep the configured vault config discoverable regardless of cwd.
"""

VAULT_CONFIG_RELPATH = Path("00-Creek-Meta") / "creek_config.yaml"
"""Canonical location of ``creek_config.yaml`` inside a scaffolded vault.

Mirrors the path written by ``creek init --vault <path>`` so callers
can resolve a vault's config without re-deriving the layout.
"""


CWD_CONFIG_PATH = Path("creek_config.yaml")
"""The working-directory config read when nothing more specific is found."""


def resolve_config_path(
    vault: Path | None,
    explicit: Path | None,
) -> Path | None:
    """Pick the effective ``creek_config.yaml`` path from CLI/env/vault inputs.

    Resolution order, highest precedence first:

    1. ``explicit`` — typically a ``--config <path>`` CLI flag.
    2. The ``CREEK_CONFIG`` environment variable, when set and
       non-empty. A non-existent target raises ``FileNotFoundError``,
       preserving the INC-008 "explicit env var declares intent"
       contract even when ``--vault`` is also supplied (issue #322).
    3. ``<vault>/00-Creek-Meta/creek_config.yaml``, when *vault* is
       supplied and the file exists.
    4. ``None`` — callers fall back to :func:`load_config`'s historical
       cwd-default + warning behaviour.

    Args:
        vault: Vault root from ``--vault``, or ``None``.
        explicit: Operator-supplied config path (e.g. ``--config``), or
            ``None``.

    Returns:
        The resolved config path, or ``None`` to defer to
        :func:`load_config`'s default discovery.

    Raises:
        FileNotFoundError: When ``CREEK_CONFIG`` names a path that does
            not exist on disk.
    """
    if explicit is not None:
        return explicit
    env_value = os.environ.get(CONFIG_PATH_ENV_VAR, "").strip()
    if env_value:
        env_path = Path(env_value)
        if not env_path.exists():
            msg = (
                f"{CONFIG_PATH_ENV_VAR} points to {env_path}, but no "
                "file exists there. Unset the environment variable or "
                "correct the path."
            )
            raise FileNotFoundError(msg)
        return env_path
    if vault is not None:
        candidate = vault / VAULT_CONFIG_RELPATH
        if candidate.exists():
            return candidate
    return None


def selected_config_file(vault: Path | None) -> Path | None:
    """Return the file :func:`load_vault_config` reads for *vault*, if any.

    :func:`resolve_config_path` answers ``None`` for "defer to
    :func:`load_config`", which then still opens :data:`CWD_CONFIG_PATH` when
    it exists. A caller that fingerprints the configuration needs that file
    too, or an edit to it goes unseen (#1992).

    Args:
        vault: Vault root to resolve against, or ``None``.

    Returns:
        The config file in effect, or ``None`` when built-in defaults are.

    Raises:
        FileNotFoundError: When ``CREEK_CONFIG`` names a missing path.
    """
    resolved = resolve_config_path(vault, None)
    if resolved is not None:
        return resolved
    return CWD_CONFIG_PATH if CWD_CONFIG_PATH.exists() else None


_REMOTE_CONCURRENCY: Final[int] = 5
"""Requests in flight to a provider that answers them side by side."""


class LLMConfig(BaseModel):
    """LLM provider configuration."""

    provider: str = "ollama"
    """LLM backend — ``ollama`` (local), ``anthropic``, ``openai``, ``gemini``,
    or ``enclave`` (attested GPU-CC)."""

    model: str | None = None
    """Model identifier recognised by the chosen provider.

    ``None`` (the default) means "use the provider's own default model" —
    each provider resolves it locally (e.g. ``mistral`` for Ollama). An
    explicit value is always honored verbatim, whatever the provider.
    """

    ollama_url: str = "http://localhost:11434"
    """Base URL for the Ollama API server."""

    api_base: str | None = None
    """Optional base-URL override for a cloud provider's SDK (e.g. an
    OpenAI-compatible gateway). ``None`` lets the SDK use its default endpoint
    or its own ``*_BASE_URL`` environment variable. Never holds a secret."""

    api_key_env: str | None = None
    """BYOK: name of the environment variable holding this stage's API key.

    "Bring your own key" — point the ``generation`` (or any) stage at a
    **user-supplied** provider key held in a named environment variable (e.g.
    ``CREEK_BYOK_ANTHROPIC_KEY``) instead of the operator's default
    (``ANTHROPIC_API_KEY`` / ``OPENAI_API_KEY`` / ``GOOGLE_API_KEY``). This holds
    a **variable name, never a key value**, so the key stays in the environment
    only — never persisted in config or logged. ``None`` uses the provider's
    default env var (behaviour unchanged). Does not relax the ``ModelRouter``
    INTIMATE chokepoint: BYOK only affects OPEN/PERSONAL cloud stages; INTIMATE
    is still redirected to a local/enclave provider before any key is read."""

    request_timeout_seconds: float | None = Field(default=None, gt=0.0)
    """Seconds to wait for one answer from the ``ollama`` provider.

    ``None`` (the default) waits ten minutes on the owner's own computer, where
    a model running without a graphics chip can take minutes over one note, and
    30 seconds in a managed vault, where a caller is waiting (#2404). Raise it
    for a slower computer or a larger model; other providers do not read it."""

    context_tokens: int | None = Field(default=None, gt=0)
    """Tokens of room to ask the ``ollama`` provider for, prompt and answer together.

    ``None`` (the default) asks for what each prompt needs on the owner's own
    computer, and leaves a managed vault's Ollama at its own setting. Ollama's
    default of 4,096 is less than Creek's instructions and one long note, and it
    drops what does not fit without an error, instructions first (#2413). Lower
    it on a computer short of memory; other providers do not read it."""

    reasoning_effort: Literal["low", "medium", "high"] | None = None
    """Optional ``reasoning_effort`` sent by the ``openai`` provider.

    A reasoning model behind an OpenAI-compatible endpoint can spend a whole
    ``max_tokens`` allowance on hidden reasoning and return empty content —
    the OpenAI-side counterpart of Ollama's ``think: False``. ``None`` (the
    default) sends no field at all, because a non-reasoning OpenAI model
    rejects it. Other providers do not read it."""

    enclave_url: str | None = None
    """Base URL of the attested GPU-CC enclave endpoint (provider ``enclave``).

    The enclave provider verifies remote attestation at ``{enclave_url}/attestation``
    before sending any prompt to ``{enclave_url}/generate``. ``None`` means the
    enclave is unconfigured and the provider refuses to run. Never holds a secret."""

    enclave_expected_measurement: str | None = None
    """The attestation measurement the enclave must present before any egress.

    This is the "attest, then mount" policy: the ``enclave`` provider refuses to
    send a prompt unless the enclave's attested measurement equals this value, so
    ``is_cloud=False`` is defended in code — a mis-set flag cannot leak intimate
    content because the measurement gate stands in front of every call. ``None``
    means no attestation policy is configured, and the provider fails closed."""

    enclave_attestation_pubkey: str | None = None
    """Hex-encoded Ed25519 **public** key that anchors the enclave attestation.

    The root of trust: the enclave signs each attestation quote (its measurement
    bound to a fresh, caller-supplied nonce) with the matching private key, and
    the provider verifies that signature against this public key before any prompt
    egresses. This is what makes the attestation *cryptographic* rather than a
    bare string match — an impersonator without the private key cannot forge a
    quote, and the nonce defeats replay. It is a **public** key, so it is not a
    secret; ``None`` means no trust anchor is configured and the provider fails
    closed. See ADR-0006."""

    batch_size: int = Field(default=50, ge=1)
    """Number of items to process per LLM batch call.

    Must be at least 1: a value below 1 would feed ``encode(batch_size=0)`` in
    the embeddings pass (``creek/link/embeddings.py``) and process nothing, so
    the misconfig fails fast at load time instead of silently doing no work."""

    max_concurrent: int | None = Field(default=None, ge=1)
    """Maximum number of concurrent LLM requests; :attr:`concurrency` reads it.

    ``None`` (the default) sends ``ollama`` one at a time and any other
    provider five. Ollama answers one at a time unless it is started with
    ``OLLAMA_NUM_PARALLEL``, and a request it is holding back uses up its own
    :attr:`request_timeout_seconds` while it waits: on a computer without a
    graphics chip, 35 of 52 notes were given up on that way (#2466).

    Must be at least 1: a value below 1 would build a ``BoundedSemaphore(0)``
    in the per-provider classify pool (PR #799) and hang forever on the first
    ``acquire()``, so the misconfig fails fast at load time instead."""

    unclassified_threshold: float = Field(default=0.55, ge=0.0, le=1.0)
    """Per-dimension confidence floor below which Mode / Orientation /
    Dosage default to ``unclassified`` rather than the model's pick (FEAT-017).

    Frequency, Phase, and Voice Register are not gated by this knob —
    they are more stable signals empirically and using them is the
    point of having an LLM pass at all. The 0.55 default is deliberately
    lenient; tighten it once a calibration set exists (FEAT-017b) and
    the per-dimension agreement rate on your corpus is known.
    """

    @property
    def concurrency(self) -> int:
        """How many requests to have in flight at once.

        Returns:
            :attr:`max_concurrent` when the owner set it, else what suits the
            provider.
        """
        if self.max_concurrent is not None:
            return self.max_concurrent
        return 1 if self.provider == "ollama" else _REMOTE_CONCURRENCY

    @field_validator("provider")
    @classmethod
    def _known_provider(cls, value: str) -> str:
        """Fail fast at config-load on an unregistered provider.

        Validates against the live provider registry so a typo like
        ``provider: anthropics`` raises here — at parse time — instead of
        surfacing as a ``ValueError`` from ``build_provider`` mid-run. The
        valid set is read from the registry, never re-listed, so it cannot
        drift.

        Args:
            value: The configured provider string.

        Returns:
            *value* unchanged when it names a registered provider.

        Raises:
            ValueError: When *value* names no registered provider.
        """
        from creek.classify.llm.providers import known_providers

        known = known_providers()
        if value not in known:
            joined = ", ".join(known)
            msg = f"unknown LLM provider {value!r}; expected one of: {joined}"
            raise ValueError(msg)
        return value

    @model_validator(mode="after")
    def _ollamas_cloud_is_its_own_provider(self) -> Self:
        """Name the route that runs a model on Ollama's own servers (#2667).

        ``provider: ollama`` with a model called ``…-cloud`` or ``…:cloud`` dials
        this computer, and the daemon here forwards the text. Every privacy rule
        goes by the provider's name, so such a config gets the name of a cloud
        provider, and each rule holds for it without a case of its own.

        Returns:
            The config itself.
        """
        from creek.classify.llm.local_boundary import CLOUD_TAG, OLLAMA_CLOUD

        if self.provider == "ollama" and CLOUD_TAG.search(self.model or ""):
            self.provider = OLLAMA_CLOUD
        return self

    def with_model(self, model: str) -> Self:
        """Return this config with another *model*, checked like any other.

        ``model_copy`` checks nothing, so a model that Ollama runs on its own
        servers would keep the name of the local provider.

        Args:
            model: The model's name.

        Returns:
            A new config.
        """
        return self.model_validate(self.model_dump() | {"model": model})

    @field_validator("api_key_env")
    @classmethod
    def _api_key_env_is_a_name(cls, value: str | None) -> str | None:
        """Reject an ``api_key_env`` that looks like a pasted key, not a var name.

        The field's whole safety property is "holds a variable name, never a
        secret." An accidentally-pasted key would be serialized into
        ``creek_config.yaml`` and echoed into "not set" error messages, so it is
        rejected fail-fast at config-load: the value must be a valid environment
        variable identifier and must not begin with a known provider-key prefix.

        Args:
            value: The configured ``api_key_env`` (``None`` when unset).

        Returns:
            The trimmed variable name, or ``None`` when unset/blank.

        Raises:
            ValueError: When the value is not a plausible env var name.
        """
        if value is None:
            return None
        name = value.strip()
        if not name:
            return None
        looks_like_key = name.startswith(("sk-", "sk_", "AIza", "AKIA"))
        if looks_like_key or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
            msg = (
                "api_key_env must be an environment variable NAME "
                "(e.g. CREEK_BYOK_ANTHROPIC_KEY), not an API key value"
            )
            raise ValueError(msg)
        return name


_LLM_SCALAR_STAGES = ("default", "classification", "generation", "frontend")
"""Stages that resolve to a single :class:`LLMConfig` (``writing_desk`` is a
role *map*, handled separately by the router in #648)."""


class LLMRoutingConfig(BaseModel):
    """Per-stage LLM routing (#642), backward-compatible with a flat block.

    A vault's ``llm:`` block is accepted in two shapes:

    * **legacy flat** — ``{provider, model, …}`` (an :class:`LLMConfig`) is
      promoted to ``default`` so every stage resolves to it (pre-#642
      behaviour, and the shape an env override ``CREEK_LLM='{"provider":…}'``
      produces);
    * **per-stage map** — ``{default, classification, generation, frontend,
      writing_desk}``.

    Unset scalar stages fall back to :attr:`default`; :attr:`default` itself
    falls back to a plain :class:`LLMConfig` (local Ollama). The per-stage
    *resolution* and the ``Intimate``-never-cloud rule live in
    :class:`~creek.classify.llm.router.ModelRouter`, not here — this model only
    holds and normalises the config.
    """

    default: LLMConfig = Field(default_factory=LLMConfig)
    """The fallback config for any stage without its own entry."""

    classification: LLMConfig | None = None
    """Override for the classification stage; ``None`` falls back to default."""

    generation: LLMConfig | None = None
    """Override for the generation stage; ``None`` falls back to default."""

    frontend: LLMConfig | None = None
    """Reserved for the OpenClaw frontend (schema-only until it lands, #642)."""

    writing_desk: dict[str, LLMConfig] = Field(default_factory=dict)
    """Writing Desk role -> model map (resolved by the router in #648)."""

    @model_validator(mode="before")
    @classmethod
    def _accept_legacy_flat(cls, data: object) -> object:
        """Promote a legacy flat ``LLMConfig`` (or its mapping) to ``default``.

        A bare :class:`LLMConfig` instance — e.g.
        ``CreekConfig(llm=LLMConfig(...))`` — or a flat mapping carrying any
        :class:`LLMConfig` field with no per-stage key is the old single-block
        shape; wrap it as ``{"default": <it>}`` so it keeps working unchanged.

        Args:
            data: The raw input to validation (mapping, ``LLMConfig``, or other).

        Returns:
            ``data`` unchanged, or ``{"default": data}`` when it is a legacy
            flat block.
        """
        if isinstance(data, LLMConfig):
            return {"default": data}
        if not isinstance(data, dict):
            return data
        stage_keys = {*_LLM_SCALAR_STAGES, "writing_desk"}
        legacy_keys = set(LLMConfig.model_fields)
        keys = set(data)
        if keys & legacy_keys and not (keys & stage_keys):
            return {"default": data}
        return data

    def for_stage(self, stage: str) -> LLMConfig:
        """Return the :class:`LLMConfig` for *stage*, falling back to default.

        Args:
            stage: A scalar stage name (``default`` / ``classification`` /
                ``generation`` / ``frontend``). Any other value (including a
                role name or a typo) safely resolves to :attr:`default`.

        Returns:
            The stage's configured :class:`LLMConfig`, or :attr:`default`.
        """
        if stage in _LLM_SCALAR_STAGES:
            return getattr(self, stage) or self.default
        return self.default

    def iter_stage_configs(self) -> "Iterator[tuple[str, LLMConfig]]":
        """Yield ``(stage_label, LLMConfig)`` for every configured stage.

        ``default`` first, then each set scalar-stage override, then every
        ``writing_desk`` role (labelled ``writing_desk.<role>``). The label lets
        callers name the offending stage in messages.

        Yields:
            ``(label, config)`` pairs across all configured stages.
        """
        yield "default", self.default
        for stage in _LLM_SCALAR_STAGES:
            if stage != "default" and (cfg := getattr(self, stage)) is not None:
                yield stage, cfg
        for role, cfg in self.writing_desk.items():
            yield f"writing_desk.{role}", cfg

    def all_configs(self) -> list[LLMConfig]:
        """Return every distinct :class:`LLMConfig` this routing can resolve.

        Used by the cloud-consent preflight so a cloud provider configured for
        *any* stage (not just ``default``) is caught before the run starts.

        Returns:
            ``default`` plus each set scalar-stage override and every
            ``writing_desk`` role config.
        """
        return [cfg for _, cfg in self.iter_stage_configs()]


class EmbeddingsConfig(BaseModel):
    """Embedding model configuration.

    Embeddings are local-only by design — unlike ``llm.provider``, there is no
    cloud backend selection here, so vault text never leaves the device for
    linking (see ``docs/architecture/ADR/0004-embeddings-stay-local.md``).
    """

    model: str = "all-MiniLM-L6-v2"
    """Sentence-transformer model used to generate embeddings (always local).

    Changing it invalidates the on-disk vector cache: every fragment must be
    re-embedded and ``similarity_threshold`` re-calibrated for the new model.
    """

    similarity_threshold: float = 0.75
    """Minimum cosine similarity for linking fragments."""

    resonance_method: Literal["exact", "topk"] = "exact"
    """Resonance-discovery strategy.

    ``exact`` (default) emits every above-``similarity_threshold`` pair — the
    validated, exhaustive path. ``topk`` keeps only each fragment's
    ``resonance_top_k`` most-similar above-threshold neighbours, bounding the
    edge set to O(n·k) for large vaults; its output is always a subset of the
    exact path's edges.
    """

    resonance_top_k: int = Field(default=10, ge=1)
    """Per-fragment neighbour cap when ``resonance_method = "topk"``."""

    cache_dir: str | None = None
    """Local directory for caching downloaded models."""

    batch_size: int = 32
    """Number of texts to encode per batch."""


class OCRConfig(BaseModel):
    """OCR configuration."""

    enabled: bool = True
    """Whether to run OCR on image-based sources."""

    engine: str = "pytesseract"
    """OCR engine to use."""

    languages: list[str] = Field(default_factory=lambda: ["eng"])
    """Tesseract language codes for OCR."""

    min_confidence: float = Field(default=0.6, ge=0.0, le=1.0)
    """Minimum OCR confidence below which a fragment is tagged in frontmatter.

    Image and scanned-PDF ingestors compare the per-page confidence
    reported by the engine to this threshold; a fragment whose OCR
    score falls below it is tagged ``review: pending_review`` in
    frontmatter so a human can verify the recovered text.
    """


class LinkingConfig(BaseModel):
    """Linking pipeline configuration.

    Unknown keys are ignored, so a ``creek_config.yaml`` still carrying the
    deleted ``temporal_window_hours`` or ``thread_union_without_embeddings``
    (#2159) loads unchanged; neither has any effect.
    """

    thread_min_fragments: int = 3
    """Minimum fragments required to form a Thread."""

    eddy_min_fragments: int = 5
    """Minimum fragments required to form an Eddy."""

    hierarchy_sibling_skip_window: int = Field(default=2, ge=0)
    """FEAT-024 sibling-suppression window for hierarchy-aware linking.

    With re-atomization (FEAT-020..023) every parent fragment shares the
    vault with its own children, and adjacent children of one parent are
    usually topically continuous — so naive cosine similarity emits noise
    instead of meaningful resonances. The embedding linker drops pairs
    that are ancestor/descendant unconditionally, and pairs that share a
    parent and sit within this many positions of each other in the
    parent's ``child_ids`` list. ``0`` disables sibling suppression
    entirely (ancestor suppression still applies); the default of ``2``
    skips immediate and one-removed neighbours on either side.
    """

    # ---- Detector thresholds (issue #880) ----
    #
    # Every default below is the exact value of the module-private constant
    # it replaces, so a vault whose creek_config.yaml predates these keys
    # clusters identically after the upgrade.

    eddy_eps: float = Field(default=0.3, gt=0.0, lt=1.0)
    """Maximum cosine *distance* for a DBSCAN neighbour in eddy detection.

    ``0.3`` means an edge exists between two fragments at cosine similarity
    ``>= 0.70``. Lowering it tightens every cluster; it cannot, on its own,
    separate a continuous message stream (see ``stream_platforms``).
    """

    eddy_min_samples: int = Field(default=5, ge=1)
    """Minimum neighbourhood size for a DBSCAN core point in eddy detection."""

    eddy_correlation_threshold: float = Field(default=0.3, ge=0.0, le=1.0)
    """Absolute Spearman ceiling above which a cluster is thread-like.

    A candidate eddy whose content drift correlates with chronological rank
    at or above this value is a directional progression, and is filtered out
    of the eddy set rather than emitted as a topic cluster.
    """

    thread_window_days: int = Field(default=30, ge=1)
    """Sliding-window width, in days, for thread detection."""

    thread_similarity_threshold: float = Field(default=0.6, ge=0.0, le=1.0)
    """Cosine similarity a pair must strictly exceed to join one thread."""

    # ---- Cluster-size guardrail (issue #880) ----

    cluster_size_ceiling: int = Field(default=500, ge=1)
    """Absolute member count below which a cluster is never split.

    The effective ceiling is ``max(cluster_size_ceiling, floor(corpus_size *
    cluster_max_fraction))``: the absolute floor dominates ordinary vaults,
    so the guardrail stays inert until a corpus is large enough for
    degeneration to matter.
    """

    cluster_max_fraction: float = Field(default=0.10, gt=0.0, le=1.0)
    """Largest share of the corpus a single eddy or thread may hold.

    ``1.0`` is the documented opt-out: one cluster may then span everything.
    """

    cluster_split_max_depth: int = Field(default=3, ge=0)
    """Re-clustering rounds allowed per oversized cluster.

    ``0`` disables splitting entirely, sending any oversized cluster
    straight to noise.
    """

    eddy_split_eps_step: float = Field(default=0.05, gt=0.0, lt=1.0)
    """Amount ``eddy_eps`` is tightened by on each re-clustering round."""

    thread_split_similarity_step: float = Field(default=0.1, gt=0.0, lt=1.0)
    """Amount ``thread_similarity_threshold`` is raised on each round."""

    # ---- Message-stream segmentation (issue #880) ----

    stream_platforms: list[str] = Field(
        default_factory=lambda: ["discord", "email"],
    )
    """Source platforms whose fragments are cut into conversation episodes.

    A continuous chat stream violates the precondition both detectors rely
    on — clusters separated by low-density regions — so it is partitioned
    into independent clustering domains *before* any similarity graph is
    built. The default names the two platforms Creek already routes to the
    ``01-Fragments/Messages/`` subfolder. An empty list disables
    segmentation. Values must be :class:`~creek.models.SourcePlatform`
    members.
    """

    stream_episode_max_gap_hours: int = Field(default=24, ge=1)
    """Inactivity gap, in hours, that ends a conversation episode.

    The conversational rule: people stop talking, and that silence is the
    real topic boundary. Inclusive — a gap exactly this long does not cut.
    """

    stream_episode_max_span_days: int = Field(default=30, ge=1)
    """Maximum span, in days, of a single conversation episode.

    The backstop for a channel that never falls idle, so a permanently-busy
    channel yields channel-month units rather than one multi-year blob.
    Inclusive — a span exactly this long does not cut.
    """

    @field_validator("stream_platforms")
    @classmethod
    def _validate_stream_platforms(cls, value: list[str]) -> list[str]:
        """Reject platform names that no ingestor can ever produce.

        Args:
            value: The configured platform values.

        Returns:
            The value unchanged when every entry names a
            :class:`~creek.models.SourcePlatform` member.

        Raises:
            ValueError: If any entry is not a known source platform — a
                typo would otherwise disable segmentation silently.
        """
        from creek.models import SourcePlatform

        known = {platform.value for platform in SourcePlatform}
        unknown = [name for name in value if name not in known]
        if unknown:
            msg = (
                f"unknown source platform(s) in stream_platforms: "
                f"{', '.join(sorted(unknown))}; "
                f"valid values are {', '.join(sorted(known))}"
            )
            raise ValueError(msg)
        return value


ReatomizeDirection: TypeAlias = Literal["auto", "split"]
"""The FEAT-023 directions ``classification.reatomize_direction`` accepts."""


class ClassificationConfig(BaseModel):
    """Classification pipeline configuration.

    Unknown keys are ignored, so a ``creek_config.yaml`` still carrying the
    keyword classifier's ``confidence_threshold`` or ``reatomize_threshold``
    (both deleted in #2157) loads unchanged; neither has any effect.
    """

    reclassify_on_edit_threshold: float = Field(default=0.9, ge=0.0, le=1.0)
    """Body-similarity floor below which an edited mutable source unit is
    flagged for re-classification (#675 / SPEC R1).

    When a journal/markdown fragment is updated in place, its body is compared
    to the prior version (``difflib`` ratio in ``[0, 1]``). At/above this
    threshold the edit is *trivial* (typo, whitespace) and classifications are
    preserved; below it the change is *material* and the fragment's
    ``classification_method`` is cleared so the next classify pass re-does only
    that fragment (cooperating with OPS-001, no global ``--force``). ``0.0``
    disables flagging (always preserve)."""

    auto_classify_sources: list[str] = Field(
        default_factory=lambda: ["claude", "chatgpt", "discord"],
    )
    """Sources that are auto-classified without human review."""

    human_review_sources: list[str] = Field(
        default_factory=lambda: ["journal"],
    )
    """Sources that require human review after classification."""

    join_short_chats: bool = True
    """Whether short chat messages are joined before they are sorted (ADR-0023).

    Messages of at most 60 words that follow each other in one conversation
    become one note of at most 300 words, as private as the most private of
    them. ``False`` sorts every message by itself. Notes that were joined
    already stay joined.
    """

    reatomize: bool = False
    """Opt-in switch for FEAT-023 verdict-driven re-atomization.

    When ``False`` (default) the classify pipeline behaves exactly as
    it did before FEAT-023: a single pass over each fragment, no
    structural decomposition. When ``True``, a note whose writer moves
    through several phases is cut where the phase changes (#2588,
    :mod:`creek.classify.turns`), at the cost of one more model call for every
    note of more than one passage, and one for each part it may turn into, also
    when it then stays whole. A note that failed to get a verdict is left for the
    next pass. A verdict that names no frequency triggers the
    zoom-in splitter (FEAT-021), recursing until the model accepts a leaf,
    a terminal level, or :attr:`reatomize_max_depth`. Every child is
    classified by the model or left unclassified (#2157). Fragments the splitter is
    the wrong tool for — chat messages, which the retired FEAT-022
    aggregator was to have coarsened (issue #1342, ADR-0011) — are left
    exactly as they are.
    """

    reatomize_max_depth: int = Field(default=4, ge=1)
    """Hard ceiling on FEAT-023 recursion depth.

    Caps unbounded zoom-in on a fractal document. Counted from the
    root fragment (depth 0). Once reached, the orchestrator accepts
    whatever classification it has, even if still ``unclassified``.
    """

    reatomize_direction: ReatomizeDirection = "auto"
    """FEAT-023 direction-choice override.

    ``"auto"`` (default) routes by ``source.platform`` and ``level``
    per the heuristic in :mod:`creek.classify.reatomize`. ``"split"``
    forces zoom-in regardless of source, chat messages included — useful for
    triage runs over a known-uniform corpus. The third value this field once accepted,
    ``"aggregate"``, was retired with the operator it selected (issue
    #1342, ADR-0011) and is now rejected outright; see
    :meth:`reject_retired_aggregate_direction`.
    """

    @field_validator("reatomize_direction", mode="before")
    @classmethod
    def reject_retired_aggregate_direction(cls, v: object) -> object:
        """Refuse the retired ``aggregate`` direction instead of coercing it.

        Runs ``mode="before"`` so the stale value is caught with its own
        message rather than by pydantic's generic "not a permitted
        literal" error, which would tell an operator what is legal but
        not what happened to the value in their YAML.

        Rejecting is deliberate: mapping ``aggregate`` to ``auto`` would
        be a *behaviour change*, not a migration. Under the retired
        value a non-chat fragment stopped where it was; under ``auto``
        the same fragment splits, minting child fragments in a vault
        that never had them. Failing loudly is both the honest answer
        and the strictly behaviour-preserving one.

        Args:
            v: The raw ``reatomize_direction`` value from YAML, env or a
                direct constructor call, before literal validation.

        Returns:
            ``v`` unchanged for every value other than ``"aggregate"``;
            pydantic then validates it against the ``Literal``.

        Raises:
            ValueError: If ``v`` is ``"aggregate"``.
        """
        if v == "aggregate":
            msg = (
                "classification.reatomize_direction: 'aggregate' was retired "
                "with the FEAT-022 zoom-out aggregator (issue #1342, "
                "ADR-0011) — it selected an operator no production code path "
                "ever invoked, so the setting did nothing. Use 'auto' or "
                "'split'. Note that 'auto' is not a drop-in replacement: it "
                "splits fragments this value left untouched. Short chat "
                "messages are joined by classification.join_short_chats."
            )
            raise ValueError(msg)
        return v

    weighted_classification: bool = False
    """Opt-in switch for weighted classification across the holarchy.

    When ``False`` (default) the classify pipeline writes a single
    canonical pick per dimension to
    :attr:`Fragment.frequency` / :attr:`Fragment.wavelength` /
    :attr:`Fragment.voice` and leaves :attr:`Fragment.weighted` as
    ``None``. When ``True``, every fragment whose classification
    actually reaches the LLM also gets a
    :class:`~creek.classify.weighted.WeightedFragmentClassification`
    persisted to :attr:`Fragment.weighted`; the legacy single-pick
    fields are derived from the top weighted entries so downstream
    consumers (lint, compile, voice-skill generation) keep reading a
    canonical pick.

    Those derived fields are **merged** over the fragment via
    :meth:`WeightedFragmentClassification.merge_onto`, not written over
    it: a dimension the model said nothing about keeps whatever value
    the fragment already carried. That, plus the author-stance
    (``confidences``) axis added alongside it, is what makes the
    weighted path reach the **same privacy tier as the single-pick
    path for the same model verdict** — before #1309 a
    confessional+conviction verdict escalated to INTIMATE on the
    single-pick path and stayed OPEN here.

    Rule-confident fragments are NOT re-classified —
    :attr:`Fragment.weighted` stays ``None`` for those even with this
    flag on. This preserves the FEAT-017 cost gate that already keeps
    the LLM from re-running over high-confidence rule picks. A fragment
    whose weighted call reaches the LLM but *fails* (provider
    unavailable, transport error, unparseable payload) likewise keeps
    :attr:`Fragment.weighted` as ``None``, along with its honest
    ``rules`` provenance, rather than persisting a fabricated all-zero
    profile (#1330).
    """


class ContextConfig(BaseModel):
    """Non-user content handling configuration.

    Controls how content authored by others (e.g. Discord messages,
    collaborative documents) is represented in the vault.
    """

    mode: str = "context_metadata"
    """Handling mode: ``context_metadata``, ``low_priority``, or ``skip``.

    - ``context_metadata``: Store others' content as context in the user's
      fragment; do not index separately.
    - ``low_priority``: Ingest as separate fragments with ``author: other``
      and reduced quality scores; exclude from voice proxy.
    - ``skip``: Drop others' content entirely; preserve only user's words.
    """

    quality_penalty: float = 0.5
    """Multiplier applied to quality scores for ``low_priority`` fragments."""

    @field_validator("mode")
    @classmethod
    def validate_mode(cls, v: str) -> str:
        """Validate that *v* is a recognised content handling mode.

        Args:
            v: Mode string to validate.

        Returns:
            The validated mode string.

        Raises:
            ValueError: If the mode is not one of the allowed values.
        """
        allowed = {"context_metadata", "low_priority", "skip"}
        if v not in allowed:
            msg = f"Invalid context mode: {v!r}. Must be one of {allowed}"
            raise ValueError(msg)
        return v

    @field_validator("quality_penalty")
    @classmethod
    def validate_quality_penalty(cls, v: float) -> float:
        """Validate quality penalty is in [0.0, 1.0].

        Args:
            v: Penalty multiplier to validate.

        Returns:
            The validated penalty value.

        Raises:
            ValueError: If the penalty is outside the valid range.
        """
        if not 0.0 <= v <= 1.0:
            msg = f"quality_penalty must be in [0.0, 1.0], got {v}"
            raise ValueError(msg)
        return v


class RedactionConfig(BaseModel):
    """Redaction scanner configuration."""

    enabled: bool = True
    """Whether to run the PII redaction scanner."""

    dry_run: bool = False
    """If ``True``, report redactions but do not apply them."""

    custom_patterns: dict[str, str] = Field(default_factory=dict)
    """Extra regex patterns (name -> pattern) for the scanner."""

    false_positive_allowlist: list[str] = Field(default_factory=list)
    """Exact strings that are never flagged.

    An entry is compared with a whole match, and with the whole token around
    it: an unbroken run of 20 or more letters, digits and ``- _ / + =``.

    Text joined to a match in such a token is masked with it, so
    ``order-555-123-4567-confirmation`` becomes one marker. Listing that whole
    token masks only the phone number inside it.

    **Never list a token that holds a real secret.** Only the part a pattern
    matched is then masked, and the rest of the secret stays readable (#909).

    An entry also stops applying to a token that more of those characters have
    joined onto, because it is then a different, longer token.
    """

    supported_extensions: list[str] = Field(
        default_factory=lambda: [
            ".txt",
            ".md",
            ".json",
            ".py",
            ".env",
            ".yaml",
            ".toml",
            ".csv",
        ],
    )
    """File extensions the scanner will process."""

    exclude_patterns: list[str] = Field(
        default_factory=lambda: [".git", "node_modules"],
    )
    """Directory name patterns to exclude from recursive scanning."""

    min_confidence: float = Field(default=0.6, ge=0.0, le=1.0)
    """Confidence threshold for the generic high-entropy secret detector.

    Higher values demand more entropy before flagging a substring; ``0.0``
    catches everything that looks base64-ish, ``1.0`` requires near-random
    output. The default ``0.6`` corresponds to exactly 3.7 bits/char —
    the ``2.5`` floor plus ``0.6`` of the span up to the ``4.5`` ceiling —
    which suppresses most natural-language false positives. Raising it is
    the supported way to trade detector reach for fewer false positives:
    it narrows both the whole-run and the sub-run window gate.
    """

    replacement_template: str = "[REDACTED:{name}]"
    """Format string used by :class:`creek.redact.redactor.Redactor`.

    Must contain the ``{name}`` placeholder so the matched pattern's name
    is interpolated into the marker. Other format placeholders are
    rejected at validation time to surface typos early.
    """

    @field_validator("replacement_template")
    @classmethod
    def validate_replacement_template(cls, v: str) -> str:
        """Reject templates lacking ``{name}`` or carrying other placeholders."""
        # Format with a sentinel; if substitution didn't change the string,
        # `{name}` was absent. KeyError/IndexError/ValueError surface unknown
        # placeholders like `{type}` or malformed format specs.
        try:
            formatted = v.format(name="\x00creek_name_sentinel\x00")
        except (KeyError, IndexError, ValueError) as exc:
            msg = (
                f"replacement_template {v!r} has invalid placeholders; "
                "only '{name}' is supported."
            )
            raise ValueError(msg) from exc
        if formatted == v:
            msg = f"replacement_template {v!r} must include the '{{name}}' placeholder."
            raise ValueError(msg)
        return v


_READONLY_SCOPES: set[str] = {
    "https://www.googleapis.com/auth/drive.readonly",
}


class GoogleDriveConfig(BaseModel):
    """Google Drive configuration (READ-ONLY scopes enforced)."""

    credentials_file: str = "credentials.json"
    """Path to the OAuth2 credentials file."""

    token_file: str = "token.json"
    """Path to the cached OAuth2 token file."""

    scopes: list[str] = Field(
        default_factory=lambda: [
            "https://www.googleapis.com/auth/drive.readonly",
        ],
    )
    """OAuth2 scopes — **must** be read-only."""

    staging_dir: str = "google-drive-export/"
    """Local directory for staging downloaded files."""

    @field_validator("scopes")
    @classmethod
    def validate_readonly_scopes(cls, v: list[str]) -> list[str]:
        """Enforce read-only scopes.

        Args:
            v: List of OAuth2 scope strings.

        Returns:
            The validated list of scopes.

        Raises:
            ValueError: If any scope is not in the read-only allowlist.
        """
        for scope in v:
            if scope not in _READONLY_SCOPES:
                msg = f"Only read-only scopes allowed. Got: {scope}"
                raise ValueError(msg)
        return v


class DiscordFilterConfig(BaseModel):
    """Configuration for Discord pre-ingestion filtering.

    This is the class :class:`creek.clean.filters.discord.DiscordFilter`
    actually runs on — that module imports it from here rather than
    declaring its own (#1519). It used to declare its own, and the two
    drifted: this block said ``min_message_length = 10`` while the filter
    ran on ``min_length = 3``, so an operator reading the config saw a
    threshold three times the real one.

    The direction of the dependency is forced. ``creek/config.py`` cannot
    import ``creek.clean``: ``creek/clean/__init__.py`` reaches
    ``creek.clean.context``, which imports :class:`ContextConfig` back out
    of this module. The canonical model therefore lives here and the filter
    imports it, which is the shape :class:`ContextConfig` and
    :class:`OCRConfig` already use.

    All filter rules are enabled by default. Set individual flags to
    ``False`` to disable specific rules.
    """

    skip_bots: bool = True
    """Skip messages whose author is flagged ``isBot``."""

    skip_emoji_only: bool = True
    """Skip messages consisting exclusively of emoji."""

    skip_commands: bool = True
    """Skip messages starting with a :attr:`command_prefixes` character."""

    skip_media_only: bool = True
    """Skip attachment-only messages that carry no text."""

    skip_below_min_length: bool = True
    """Skip messages shorter than :attr:`min_length`."""

    flag_link_dumps: bool = True
    """Skip messages that are exclusively URLs."""

    min_length: int = 3
    """Minimum content length in characters.

    Three, not the 10 this block claimed before #1519. Ten would drop every
    3-to-9 character Discord message, which is a data-retention change
    rather than a tidy-up, so the value that actually runs wins.
    """

    command_prefixes: list[str] = Field(default_factory=lambda: ["/", "!", "."])
    """Characters that mark a message as a command invocation."""

    strip_emoji: bool = False
    """Whether to strip emoji characters out of a message Creek keeps.

    Declared, not implemented — the wire-in is tracked by #1041. Distinct
    from :attr:`skip_emoji_only`, which drops a message that is *nothing
    but* emoji: this one would edit a message Creek keeps. Different
    operations with opposite defaults, so #1519 kept both rather than
    merging them.
    """


class ChatbotFilterConfig(BaseModel):
    """Configuration for the chatbot pre-ingestion filter.

    The class :class:`creek.clean.filters.chatbot.ChatbotFilter` runs on;
    that module imports it from here (#1519). See
    :class:`DiscordFilterConfig` for why the dependency points this way.

    All thresholds are configurable to tune filtering behaviour per
    deployment without modifying code.
    """

    min_human_turn_length: int = Field(default=20, ge=0)
    """Minimum character count for human turns (below = skip)."""

    code_block_threshold: float = Field(default=0.9, ge=0.0, le=1.0)
    """Code-block ratio above which a response is flagged as code-only."""

    max_abandoned_turns: int = Field(default=2, ge=0)
    """Max turn pairs for abandoned conversation detection."""

    skip_system_prompts: bool = True
    """Whether to skip system prompt messages."""

    skip_tool_outputs: bool = True
    """Whether to skip tool/function output messages."""

    collapse_regenerations: bool = True
    """Whether to collapse consecutive assistant messages to the final one."""


class MarkdownCleaningConfig(BaseModel):
    """Markdown file cleaning configuration.

    No filter-side config class exists to collapse into:
    :class:`creek.clean.filters.markdown.MarkdownFilter` takes bare scalar
    keywords. The values below are pinned equal to that constructor's
    defaults by ``tests/test_config.py``.
    """

    skip_empty_files: bool = True
    """Whether to skip files with no meaningful body content.

    No live counterpart — ``MarkdownFilter`` runs its stub check
    unconditionally. Wire-in tracked by #1041.
    """

    min_body_length: int = 10
    """Minimum character length for the body to be considered non-empty.

    Ten, matching ``MarkdownFilter(min_body_length=10)`` — the value that
    runs. This block said 50 before #1519.
    """


class GoogleDriveCleaningConfig(BaseModel):
    """Google Drive document cleaning configuration.

    :class:`creek.clean.filters.google_drive.GoogleDriveFilter` takes bare
    scalar keywords, so there is no filter-side model to collapse into.
    """

    deduplicate: bool = True
    """Whether to deduplicate downloaded documents.

    No live counterpart — ``GoogleDriveFilter.filter_batch`` always
    deduplicates. Wire-in tracked by #1041.
    """

    filter_empty_docs: bool = True
    """Whether to filter out empty or placeholder documents.

    No live counterpart — the empty check is unconditional. Tracked by
    #1041.
    """

    multi_author_threshold: float = 0.5
    """Non-owner contribution ratio above which a doc is flagged for review.

    Named and valued after ``GoogleDriveFilter(multi_author_threshold=0.5)``,
    the value that runs. This block called it ``max_collaboration_ratio``
    and said 0.9 before #1519.
    """


class ValidationConfig(BaseModel):
    """Content validation configuration.

    Scoped to what :class:`creek.clean.validator.FragmentValidator`
    actually checks. Its whole surface is required fields, encoding,
    timestamps, author and content length — there is no word count and no
    stop-word check anywhere in it, so #1519 moved ``min_words`` and
    ``max_stop_word_ratio`` out of this block. Their destination, the
    rule-based quality scorer, was retired by #2162, so both keys are now
    simply ignored.
    """

    min_content_length: int = 20
    """Minimum character count for valid content.

    Named after ``FragmentValidator(min_content_length=20)``. Both sides
    already agreed on 20, so this row is a pure rename.
    """

    require_metadata: bool = True
    """Whether to require metadata fields (title, date, source).

    No live counterpart — ``_check_required_fields`` is unconditional.
    Wire-in tracked by #1041.
    """


class DedupCleaningConfig(BaseModel):
    """Deduplication configuration for the hash-based deduplicator.

    Renamed from ``DeduplicationConfig`` by #1519 — that name was also
    taken by :class:`creek.clean.semantic_dedup.DeduplicationConfig`, a
    model with a completely disjoint field set. Two classes sharing one
    name is how this block came to describe neither: a reader who found one
    had no signal the other existed. The YAML block is still
    ``cleaning.deduplication`` and both leaf paths keep their names, so
    nothing operator-visible moved.

    The two models are deliberately **not** unified. This one describes
    :class:`creek.clean.dedup.Deduplicator`, whose ``__init__`` takes no
    arguments at all; the semantic one describes cosine thresholds over
    embeddings. They are different subsystems that collided on a name.
    """

    strategy: str = "fuzzy"
    """Matching strategy — ``exact`` or ``fuzzy``.

    No live counterpart: ``Deduplicator.__init__`` takes no arguments and
    holds no strategy field. Wire-in tracked by #1041.
    """

    similarity_threshold: float = 0.85
    """Minimum similarity score for fuzzy deduplication.

    No live counterpart, for the same reason as :attr:`strategy`. Not the
    same knob as the semantic deduplicator's ``duplicate_threshold``.
    """


class HygieneConfig(BaseModel):
    """Data hygiene configuration.

    ``staleness_days`` used to be one knob at 90 describing two scanners
    running at two different values, neither of which was 90. #1519 split
    it, using the names ``docs/cleaning-pipeline.md`` already promised.
    """

    track_orphans: bool = True
    """Whether to track orphaned fragments with no connections.

    No live counterpart — ``OrphanScanner.__init__`` takes only
    ``age_days``. Wire-in tracked by #1041.
    """

    orphan_age_days: int = 30
    """Minimum age in days before an unlinked fragment counts as an orphan.

    Matches ``OrphanScanner(age_days=30)``. ``creek/cli.py`` and
    ``HygieneReporter`` carry their own copies of this literal; #1519 does
    not edit either, and
    ``tests/test_cleaning_defaults_characterisation.py`` pins them
    behaviourally instead.
    """

    stale_review_days: int = 14
    """Maximum age in days before a review queue counts as stale.

    Matches ``StaleReviewScanner(age_days=14)``, with the same residual
    copies as :attr:`orphan_age_days`.
    """


_LegacyCleaningTarget = tuple[str, str, object]
"""Where a pre-#1519 cleaning key goes: ``(block, key, its old default)``."""

_LEGACY_CLEANING_KEYS: dict[tuple[str, str], _LegacyCleaningTarget] = {
    ("discord", "filter_bot_messages"): ("discord", "skip_bots", True),
    ("discord", "filter_commands"): ("discord", "skip_commands", True),
    ("discord", "min_message_length"): ("discord", "min_length", 10),
    ("chatbot", "filter_system_prompts"): ("chatbot", "skip_system_prompts", True),
    ("chatbot", "filter_tool_outputs"): ("chatbot", "skip_tool_outputs", True),
    ("chatbot", "filter_regenerations"): ("chatbot", "collapse_regenerations", True),
    ("markdown", "min_body_length"): ("markdown", "min_body_length", 50),
    ("google_drive", "max_collaboration_ratio"): (
        "google_drive",
        "multi_author_threshold",
        0.9,
    ),
    ("validation", "min_characters"): ("validation", "min_content_length", 20),
}
"""Every cleaning key #1519 renamed, relocated, or re-valued.

Note the row whose replacement has the **same name**
(``markdown.min_body_length``). It is here because
:func:`generate_default_config` dumps the whole model, so every
``creek_config.yaml`` ``creek init`` has ever written carries the old *value*
under that name. A migration keyed on renames alone would leave that
drifted value in place on every installed vault — the precise regression
this table exists to prevent.

The ``quality`` block and the two ``validation`` keys #1519 relocated into it
are gone with the rule-based quality scorer (#2162). Sub-blocks ignore keys
they do not declare, so an old file carrying them still loads.
"""

_LEGACY_STALENESS_DEFAULT: int = 90
"""The pre-#1519 default of the ``hygiene.staleness_days`` knob."""

_STALENESS_REPLACEMENTS: tuple[str, ...] = ("orphan_age_days", "stale_review_days")
"""The two hygiene knobs ``staleness_days`` fanned out into."""


def _carry_cleaning_value(
    blocks: dict[str, object],
    block: str,
    key: str,
    value: object,
) -> bool:
    """Write *value* into ``blocks[block][key]`` unless something is there.

    Args:
        blocks: The mutable copy of the ``cleaning`` mapping.
        block: Destination sub-block name.
        key: Destination key within that sub-block.
        value: The operator's value to carry forward.

    Returns:
        ``True`` if the value was written.
    """
    destination = blocks.setdefault(block, {})
    if not isinstance(destination, dict) or key in destination:
        return False
    destination[key] = value
    return True


def _migrate_cleaning_key(
    blocks: dict[str, object],
    source_block: str,
    old_key: str,
    target: _LegacyCleaningTarget,
) -> None:
    """Resolve one pre-#1519 cleaning key in place.

    The rule is that a value equal to the **old default** was never chosen
    by anyone — it is what :func:`generate_default_config` wrote — so it is
    dropped and the corrected default applies. A different value was typed
    deliberately, so it is carried to the new name.

    Args:
        blocks: The mutable copy of the ``cleaning`` mapping.
        source_block: Sub-block the legacy key was written under.
        old_key: The legacy key name.
        target: Where it goes and what its old default was.
    """
    source = blocks.get(source_block)
    if not isinstance(source, dict) or old_key not in source:
        return
    new_block, new_key, old_default = target
    value = source.pop(old_key)
    if value == old_default:
        logger.warning(
            "Your Creek config sets `cleaning.%s.%s`, which #1519 replaced "
            "with `cleaning.%s.%s`. The value found (%r) is the old default, "
            "not a deliberate choice, so Creek is adopting the corrected "
            "default instead. Delete the line from your config file.",
            source_block,
            old_key,
            new_block,
            new_key,
            value,
        )
        return
    if (new_block, new_key) == (source_block, old_key):
        source[old_key] = value
        return
    _carry_cleaning_value(blocks, new_block, new_key, value)
    logger.warning(
        "Your Creek config sets `cleaning.%s.%s`, which #1519 renamed to "
        "`cleaning.%s.%s`. Your value (%r) has been carried across; please "
        "rename the key in your config file.",
        source_block,
        old_key,
        new_block,
        new_key,
        value,
    )


def _fan_out_staleness_days(blocks: dict[str, object]) -> None:
    """Split the pre-#1519 ``hygiene.staleness_days`` knob into its two heirs.

    One knob described two scanners running at 30 and 14 days, and its own
    default of 90 was neither. An operator who left it at 90 therefore chose
    nothing, so it is dropped; any other value was deliberate and is applied
    to both heirs.

    Args:
        blocks: The mutable copy of the ``cleaning`` mapping.
    """
    hygiene = blocks.get("hygiene")
    if not isinstance(hygiene, dict) or "staleness_days" not in hygiene:
        return
    value = hygiene.pop("staleness_days")
    if value == _LEGACY_STALENESS_DEFAULT:
        logger.warning(
            "Your Creek config sets `cleaning.hygiene.staleness_days`, which "
            "#1519 split into `orphan_age_days` and `stale_review_days`. The "
            "value found (%r) is the old default, which matched neither "
            "scanner, so Creek is adopting the corrected defaults (30 and 14) "
            "instead. Delete the line from your config file.",
            value,
        )
        return
    for replacement in _STALENESS_REPLACEMENTS:
        _carry_cleaning_value(blocks, "hygiene", replacement, value)
    logger.warning(
        "Your Creek config sets `cleaning.hygiene.staleness_days`, which "
        "#1519 split into `orphan_age_days` and `stale_review_days`. Your "
        "value (%r) has been applied to both; please replace the key with "
        "whichever of the two you meant.",
        value,
    )


class CleaningConfig(BaseModel):
    """Top-level cleaning pipeline configuration."""

    @model_validator(mode="before")
    @classmethod
    def _migrate_legacy_cleaning_keys(cls, data: object) -> object:
        """Migrate pre-#1519 cleaning keys, loudly (#1519).

        A shim is required because :func:`generate_default_config` dumps the
        whole model with no hand-written key list, so every
        ``creek_config.yaml`` ``creek init`` has ever written carries all of
        this block's old key names *and* old values. The sub-models here are
        plain ``BaseModel``, whose ``extra`` default is ``ignore``, so
        without this a renamed key would be silently dropped rather than
        migrated — and, worse, an unrenamed key carrying a drifted value
        would be silently honoured, re-installing on every existing vault the
        very drift this change resolves.

        Shaped like :meth:`CreekConfig._drop_obsolete_timezone`: anything
        that is not a ``dict`` passes straight through so pydantic raises its
        own ``ValidationError``, and the input is copied rather than mutated.

        Args:
            data: The raw input to validation — a ``dict`` for YAML loads,
                but any object when a caller hands one to ``model_validate``.

        Returns:
            *data* unchanged when it is not a mapping, else a new ``dict``
            with every legacy key resolved.
        """
        if not isinstance(data, dict):
            return data
        blocks: dict[str, object] = {
            name: dict(block) if isinstance(block, dict) else block
            for name, block in data.items()
        }
        for (source_block, old_key), target in _LEGACY_CLEANING_KEYS.items():
            _migrate_cleaning_key(blocks, source_block, old_key, target)
        _fan_out_staleness_days(blocks)
        return blocks

    discord: DiscordFilterConfig = Field(
        default_factory=DiscordFilterConfig,
    )
    """Discord message cleaning settings."""

    chatbot: ChatbotFilterConfig = Field(
        default_factory=ChatbotFilterConfig,
    )
    """Chatbot export cleaning settings."""

    markdown: MarkdownCleaningConfig = Field(
        default_factory=MarkdownCleaningConfig,
    )
    """Markdown file cleaning settings."""

    google_drive: GoogleDriveCleaningConfig = Field(
        default_factory=GoogleDriveCleaningConfig,
    )
    """Google Drive document cleaning settings."""

    validation: ValidationConfig = Field(
        default_factory=ValidationConfig,
    )
    """Content validation settings."""

    deduplication: DedupCleaningConfig = Field(
        default_factory=DedupCleaningConfig,
    )
    """Deduplication settings."""

    hygiene: HygieneConfig = Field(
        default_factory=HygieneConfig,
    )
    """Data hygiene settings."""


class CompostConfig(BaseModel):
    """Compost detection configuration (FEAT-018).

    A model reads each note and answers whether it is about something its
    writer gave up (#2479). Without one, a similarity gate against curated example
    passages (``creek/generate/exemplars/compost.yaml``) stands in, and what
    it finds goes to a review queue, as a note the model answers both ways
    about does.
    """

    embedding_threshold: float = Field(default=0.6, ge=0.0, le=1.0)
    """How close to an example passage a note must come to be found without a
    model. Not read when a model judges.
    """

    llm_verification: bool = True
    """When ``True``, a model is asked about every note. When ``False``, the
    similarity gate alone looks for them: offline, but it misses most.
    """

    review_queue_relpath: str = "10-Liminal/Compost/Review"
    """Vault-relative path under which ``ambiguous`` verdicts are filed.
    Operators triage this queue manually and either promote to canonical
    compost or delete.
    """

    skip_paradox: bool = True
    """When ``True``, fragments carrying ``paradox`` in
    ``emotional_texture`` are skipped — paradoxes are contradiction-
    holding notes by design, not compost candidates. Issue #1210 moved
    the marker off ``tags`` and onto ``emotional_texture``, which is
    where the ontology spec puts it and where the classifier prompt has
    written it since #878; a fragment carrying only a ``paradox`` *tag*
    is no longer withheld. The derived notes under
    ``10-Liminal/Paradoxes/`` are a different object entirely and never
    enter compost detection — it reads ``01-Fragments/``.
    """

    exemplars_relpath: str | None = None
    """Vault-relative path to a custom exemplars YAML. When ``None``,
    the packaged default (``creek/generate/exemplars/compost.yaml``)
    is used. Read only without a model.
    """


class MiningConfig(BaseModel):
    """Configuration for ``creek mine`` thresholds (issue #340).

    The four mining strategies use independent thresholds that were
    previously hard-coded in :mod:`creek.generate.mining`. Exposing them
    here lets an operator calibrate against their actual corpus size
    without monkey-patching defaults — the canonical fix for
    "188 fragments, zero seeds" surfaced in issue #340.

    Defaults mirror the module-level constants so behaviour is
    unchanged for users who do not set the ``mining:`` section in
    ``creek_config.yaml``.

    ``similarity_liminal`` is gone (#2162): it was a Jaccard-overlap
    threshold, and the liminal x eddy strategy now compares embeddings at
    the space's calibrated ``embeddings.similarity_threshold``. An old file
    that still sets it loads unchanged; the key is ignored.
    """

    min_thread_fragments: int = Field(default=10, ge=1)
    """Threads with strictly more fragments than this become terminus
    candidates. Default ``10`` matches
    :data:`creek.generate.mining.DEFAULT_MIN_THREAD_FRAGMENTS`. Lower
    this on a small-N corpus where the typical thread is only a handful
    of fragments long.
    """

    min_chain_length: int = Field(default=3, ge=2)
    """Minimum number of fragments in a resonance chain for it to
    surface as a seed. Default ``3`` matches
    :data:`creek.generate.mining.DEFAULT_MIN_CHAIN_LENGTH`. ``2`` is
    permitted (a pair is technically a degenerate chain) for tuning
    against very small synchronicity sets.
    """

    similarity_resonance: float = Field(default=0.6, ge=0.0, le=1.0)
    """Minimum similarity for two fragments to share a resonance-chain
    edge. Default ``0.6`` matches
    :data:`creek.generate.mining.DEFAULT_SIMILARITY_RESONANCE`. The
    miner reads synchronicity records from
    ``10-Liminal/Synchronicities/`` — embeddings-only edges (those
    that never landed in a synchronicity note) do not contribute, so
    lowering this knob alone will not surface chains from an
    unpopulated synchronicities folder.
    """


class DraftConfig(BaseModel):
    """Configuration for the ``creek draft`` command.

    Carries the bidirectional grounding-guard thresholds and the default
    LLM ``max_tokens`` ceiling. The grounding guard surfaces two failure
    modes after a draft is generated:

    * **Too derivative** — at least one draft paragraph paraphrases a
      source-fragment paragraph closely (cosine similarity above
      :attr:`derivative_upper`).
    * **Too ungrounded** — fewer than :attr:`grounding_fraction_lower` of
      the draft's paragraphs clear the per-paragraph :attr:`grounding_lower`
      similarity floor against *any* source paragraph, i.e. the draft is
      conceptually invented.

    The two grounding knobs are independent: :attr:`grounding_lower`
    decides whether a single paragraph counts as grounded, while
    :attr:`grounding_fraction_lower` decides what share of the draft's
    paragraphs must be grounded for the draft to pass. An operator can
    demand a strict per-paragraph anchor (e.g. 0.4) while tolerating a
    lenient grounded fraction (e.g. 0.2), or the reverse.

    Defaults are deliberately lenient (0.85 / 0.30 / 0.30); operators
    tighten once they have a calibration set for their own corpus. All
    three knobs are cosine similarities or fractions and so must live in
    ``[0.0, 1.0]``.
    """

    derivative_upper: float = Field(default=0.85, ge=0.0, le=1.0)
    """Paragraph cosine-similarity ceiling above which a draft paragraph
    is treated as a paraphrase of a source paragraph and the draft is
    flagged ``too derivative``."""

    grounding_lower: float = Field(default=0.30, ge=0.0, le=1.0)
    """Per-paragraph cosine-similarity floor a draft paragraph must clear
    against *some* source paragraph to count as grounded. Independent of
    :attr:`grounding_fraction_lower`, which governs the whole-draft
    grounded fraction."""

    grounding_fraction_lower: float = Field(default=0.30, ge=0.0, le=1.0)
    """Minimum acceptable fraction of grounded paragraphs across the whole
    draft. A draft whose grounded fraction sits below this value is
    flagged ``too ungrounded``, even when every grounded paragraph
    individually cleared :attr:`grounding_lower`."""

    max_tokens: int | None = Field(default=None, gt=0)
    """Default ``max_tokens`` ceiling for the draft LLM call.

    ``None`` selects :data:`creek.generate.drafts.DEFAULT_DRAFT_MAX_TOKENS`
    (4096) on both ``creek draft`` and the ``creek.draft`` MCP tool. It used
    to keep the provider's built-in 1024, which stopped essays mid-sentence.
    The CLI flag overrides it per invocation. A draft cut off at this ceiling
    is flagged ``truncated`` in frontmatter and warned about on stderr."""

    cohesion: bool = Field(default=False)
    """Opt-in switch for the no-fabrication cohesion pass.

    Default ``False`` so merging the pass changes no current behaviour: a
    single-topic draft is composed exactly as before unless the operator
    passes ``creek draft --cohesion`` (or sets this to ``true`` in
    ``draft:``). When enabled — and only with the LLM available, never on
    the ``--no-llm`` path — a post-composition pass smooths abrupt seams by
    inserting transitions. The rewrite is gated by a deterministic
    entity-preservation guard (no new proper noun, number, or bespoke
    ontology term) plus a biographical-grounding re-check; any violation
    falls back to the pre-cohesion body."""


AIStyleCategory = Literal[
    "mechanical",
    "lexical",
    "rhetorical",
    "discourse",
    "citation",
]
"""The five FEAT-040 tell families. Defined here (rather than in the
``ai_style`` package) so :class:`AIStyleConfig` can validate config values
against it at parse time without importing that package — which would
create an import cycle, since ``ai_style`` imports this module. The
``ai_style`` model re-exports this as ``Category``."""


def _default_enabled_categories() -> list[AIStyleCategory]:
    """Return the default enabled tell categories — the four *voice* families.

    ``citation`` is intentionally excluded by default: citation-integrity tells
    are voice-neutral (factual integrity, not idiolect), so mixing their
    zero contributions into the scalar ``voice_distance`` would dilute the
    idiolect signal. They register normally and are surfaced by enabling the
    ``citation`` category explicitly (e.g. a "lint my draft" surface).
    """
    categories: list[AIStyleCategory] = [
        "mechanical",
        "lexical",
        "rhetorical",
        "discourse",
    ]
    return categories


def _default_category_weights() -> dict[AIStyleCategory, float]:
    """Return the default per-category divergence weights."""
    weights: dict[AIStyleCategory, float] = {
        "mechanical": 0.5,
        "lexical": 1.0,
        "rhetorical": 1.0,
        "discourse": 1.0,
        "citation": 0.5,
    }
    return weights


def _default_authorship_weights() -> dict[str, float]:
    """Return default per-platform weights for fingerprint aggregation.

    Purely user-authored sources are weighted highest; conversation
    platforms lower because only their user-turn portion is fingerprinted
    and that text is noisier.
    """
    return {
        "journal": 1.0,
        "markdown": 1.0,
        "substack": 1.0,
        "essay": 1.0,
        "email": 0.8,
        "chatgpt": 0.5,
        "claude": 0.5,
        "discord": 0.6,
    }


class AuthorConfig(BaseModel):
    """Configuration for the FEAT-041 Creek Writing Desk author subsystem."""

    max_author_rounds: int = Field(default=3, ge=1, le=10)
    """Maximum Conductor voice/reflect rounds before escalation (bounded
    ``[1, 10]``). The Conductor loops on a ``REVISE`` verdict up to this many
    times; model ids for the desk's LLM calls come from the ``llm`` section,
    never hard-coded."""

    graph_breadth_bound: int = Field(default=25, ge=1)
    """Max fragments the Graph agent's backlink walk expands at each depth
    level (open question #4). Config-bounded, not hard-coded."""

    graph_depth_bound: int = Field(default=2, ge=0)
    """Max backlink hops the Graph agent walks from its seed (``0`` = seed
    only). Config-bounded, not hard-coded."""

    retrieval_top_k: int = Field(default=5, ge=1)
    """How many top-ranked fragments the Retrieval agent surfaces as evidence."""

    voice_model: str | None = None
    """Per-agent model override for the voice call (#474). ``None`` (default)
    falls back to the shared ``llm.model`` so no model id is hard-coded in the
    desk; set it to point the owner-voice render at a stronger/cheaper tier than
    the rest of the pipeline."""

    synthesis_model: str | None = None
    """Reserved per-agent model override for the synthesis step (#474).
    Synthesis is deterministic today (it merges grounded claims with no LLM
    call), so this is documented-but-dormant: ``None`` falls back to
    ``llm.model`` and nothing reads it yet. Reserved so a future LLM synthesis
    can be tiered without a config migration."""

    reflection_model: str | None = None
    """Reserved per-agent model override for the reflection step (#474). The
    reflection node is a deterministic judge today, so like
    :attr:`synthesis_model` this is reserved-and-dormant: ``None`` falls back to
    ``llm.model``."""

    max_reproduced_tier: PrivacyTierName = "open"
    """Highest privacy tier a finished draft may reproduce **verbatim** (#1354).

    The ceiling the HARD ``privacy_compliance`` gate actually enforces is the
    *more restrictive* of this key and the medium contract's
    ``default_privacy_tier``, so a contract — which is authored inside the
    vault, at ``00-Creek-Meta/Skills/mediums/<medium>.MEDIUM.md``, alongside the
    content it is meant to protect — can only ever **narrow** the gate. Before
    #1354 the contract was the sole source, and one edited YAML line inside the
    vault disarmed the gate on both ``creek author`` and the ``creek.author``
    MCP verb.

    At the shipped default (``open``, the strictest rank) this key is the
    stricter of the pair for every one of the six shipped medium templates, so
    the contract's declared tier is inert for this gate; the contract only
    starts to matter once an operator deliberately raises this key. That
    asymmetry is the point: the permissive direction lives in
    ``creek_config.yaml``, which no template deploys and no vault-editing agent
    is expected to touch.

    Distinct from the **admission** axis owned by ``creek author
    --include-tier`` and the MCP ``privacy_tier_ceiling`` argument: those govern
    what the desk's specialists may *retrieve* as evidence; this governs what
    the finished prose may *reproduce*.
    """

    @field_validator("max_reproduced_tier", mode="before")
    @classmethod
    def _coerce_max_reproduced_tier(cls, value: object) -> str:
        """Fail closed to ``open`` for an unrecognised reproduction ceiling.

        Mirrors :meth:`creek.models.AuthorProfile._coerce_privacy_tier`: it
        **returns**, it never raises. A ``ValidationError`` escaping from here
        would turn one typo in ``creek_config.yaml`` into a crashed review
        inside a HARD privacy gate, and the pressure that follows a crashed
        gate is to skip the gate.

        Args:
            value: The raw value as YAML or the environment handed it over — a
                tier name, ``None`` for a bare ``max_reproduced_tier:`` key, or
                anything at all.

        Returns:
            The canonical tier name, or ``"open"`` (the strictest ceiling) when
            *value* is not one. The pre-INC-003 spelling ``"public"`` resolves
            to ``"open"`` through :meth:`creek.models.PrivacyTier._missing_`.
        """
        # Function-local, and it has to be: see :data:`PrivacyTierName` for the
        # import cycle that forbids reaching ``creek.models`` from module scope.
        from creek.models import PrivacyTier

        if isinstance(value, str):
            with suppress(ValueError):
                return PrivacyTier(value).value
        if value is None:
            logger.warning(
                "'author.max_reproduced_tier' is null; failing closed to %r.",
                PrivacyTier.OPEN.value,
            )
        else:
            logger.warning(
                "author.max_reproduced_tier %r is not a recognised privacy "
                "tier; failing closed to %r.",
                value,
                PrivacyTier.OPEN.value,
            )
        return PrivacyTier.OPEN.value


REPLACE_DEFAULTS_KEY: Final[str] = "replace"
"""Key that, set to ``true`` inside a weight map, drops the map's defaults."""


def _over_defaults(
    model: type[BaseModel], field_name: str | None, value: object
) -> object:
    """Lay a configured weight map over its field's defaults (#1949).

    A weight map is a table of settings, so a config that sets one entry keeps
    the shipped value of every other. Replacing the table wholesale instead
    silently dropped each default the operator had not retyped, including one
    added by a later release. ``replace: true`` inside the map asks for exactly
    the entries listed and nothing else.

    It runs before the field's own validation, so the keys, the numbers and the
    range rules are all checked on the map that takes effect.

    Args:
        model: The config model declaring the map.
        field_name: The map's field name.
        value: The raw configured value.

    Returns:
        The effective map, or *value* unchanged when it is not a mapping, so
        pydantic reports the wrong type itself.

    Raises:
        ValueError: If ``replace`` is present but is not a boolean.
    """
    if field_name is None or not isinstance(value, dict):
        return value
    entries = dict(value)
    replace = entries.pop(REPLACE_DEFAULTS_KEY, False)
    if not isinstance(replace, bool):
        msg = (
            f"`{REPLACE_DEFAULTS_KEY}` in {field_name} must be true or false: it "
            "says whether to drop the defaults, and is not a weight"
        )
        raise ValueError(msg)  # noqa: TRY004  # pydantic reports only ValueError
    if replace:
        return entries
    defaults = model.model_fields[field_name].get_default(call_default_factory=True)
    return {**defaults, **entries}


def _validate_weight(value: float, *, label: str) -> None:
    """Refuse a non-finite or negative voice weight, naming the offender.

    Shared by the AIStyleConfig weight validators so the map case and the
    scalar case cannot drift apart (#1615).

    Args:
        value: The weight to check.
        label: How to name the offending field in the error.

    Raises:
        ValueError: If *value* is NaN, infinite, or negative.
    """
    if not math.isfinite(value):
        msg = (
            f"{label} must be a finite number, got {value}; a non-finite "
            "weight makes every fingerprint rate NaN and writes a literal "
            "NaN token into voice-fingerprint.json"
        )
        raise ValueError(msg)
    if value < 0.0:
        msg = (
            f"{label} must be >= 0.0, got {value}; a negative weight is "
            "silently dropped by the fingerprint's weight > 0.0 gate, "
            "shrinking the corpus with no warning"
        )
        raise ValueError(msg)


class AIStyleConfig(BaseModel):
    """Configuration for the FEAT-040 AI-style / voice-fidelity subsystem.

    The tells are report-only measurements (owner decision on #2162): they
    are reported and never pass, fail, block or rewrite a draft. The rewrite
    loop they used to drive is gone, and with it ``voice_distance_target`` and
    ``max_revision_passes``; an old file that still sets either loads
    unchanged and the key is ignored.

    The subsystem measures how far generated text diverges from the
    user's own writing (their *voice fingerprint*) rather than from a
    generic baseline. A "tell" fires for a feature only when the draft's
    measured rate differs from the user's stored rate by more than
    :attr:`default_margin` (or a per-feature override). The scalar
    ``voice_distance`` combines the families that diverged as independent
    evidence, each weighted relative to the heaviest family in play, and a
    family inside its margin contributes nothing at all (#1936). Everything
    here is intentionally conservative: the headline correctness property is
    that the user's *own* writing must not flag.
    """

    enabled: bool = True
    """Master switch. When ``False`` the scanner returns an empty report."""

    voice_distance_upper: float = Field(default=0.35, ge=0.0, le=1.0)
    """Distance above which a draft is *reported* as diverging from the
    user's voice: ``in_voice: false`` on its rating, a ``creek lint`` finding,
    an off-voice line from ``creek voice-check``. Reported only — it never
    rewrites, rejects or blocks a draft (#2162). Capped at 1.0 because
    ``voice_distance`` never exceeds 1.0; a threshold *at* the attainable
    maximum would silently disable the report.

    **What 0.35 means, measured (#1936).** The number is unchanged, but the
    aggregation beneath it is no longer a mean over every tell, so the
    ceiling finally falls somewhere a draft can reach. ``voice_distance`` is
    now the union of per-family evidence, each family's evidence being
    ``rate / (rate + 5.0)`` once it clears its own margin, so **one
    weight-1.0 family clears 0.35 when it diverges by more than 2.69
    occurrences per 1000 words — about one per 371 words**, and milder
    divergences must accumulate across families to flag. Measured against
    the eval harness's synthetic corpus, with these defaults: the corpus's
    own entries and an on-voice candidate score 0.0000; a candidate written
    deliberately off-voice (two families) 0.9778; a synthetic specimen
    tripping one family at 53 words 0.8830. Under the old weighted mean
    those were 0.0000, 0.1012 and 0.0535 — nothing short of nine
    simultaneous families (0.3698) reached this ceiling, which is why the
    check never fired on a real draft. Full table and derivation:
    :mod:`creek.generate.ai_style.distance`; pinned by
    ``tests/generate/ai_style/test_voice_distance_discrimination.py``."""

    citation_network_checks: bool = False
    """Opt-in toggle for live external-link checking by the ``citation`` tells.

    Off by default so the scanner is fully offline (ISBN/DOI checksum +
    syntax only). When ``True``, a wired resolver may probe outbound links
    (cached, rate-limited, timeout-bounded); documented false-positive hosts
    (paywalls, libraries, the low-PMID artefact) are never reported."""

    default_margin: float = Field(default=0.5, ge=0.0)
    """Default divergence margin, in absolute rate units, a feature must
    exceed before it produces a :class:`~creek.generate.ai_style.model.Finding`.
    Rates are per-1000-words, so ``0.5`` means "half an occurrence per
    thousand words above the user's own rate"."""

    signature_polarity_threshold: float = Field(default=3.0, ge=0.0)
    """Per-1000-words rate at or above which a feature is treated as one of
    *this user's* signatures, deriving its polarity per-user (#635): the
    concern flips from over-use (``avoid``) to under-use (``signature``), so a
    draft that strips a feature the user characteristically employs raises
    voice distance instead of lowering it. Below this rate the feature keeps
    its declared (avoid) polarity. Never-legitimate artifacts (tells with
    ``margin == 0.0``: placeholder dates, fabricated citations) are exempt and
    stay ``avoid`` regardless of the user's measured rate."""

    min_fingerprint_fragments: int = Field(default=5, ge=1)
    """Below this many user-authored fragments the fingerprint is treated
    as thin: divergence contributions are softened toward the generic
    prior and reports carry a ``thin_fingerprint`` flag rather than
    flagging aggressively."""

    thin_fingerprint_softening: float = Field(default=0.25, ge=0.0, le=1.0)
    """Multiplier applied to the whole ``voice_distance`` when the
    fingerprint is thin (see :attr:`min_fingerprint_fragments`). ``0.25``
    keeps a quarter of the signal while the measurement is unreliable.

    Note what that means at the shipped numbers, which is stronger than the
    "obvious tells still surface" this used to claim: ``0.25`` is below
    :attr:`voice_distance_upper` of ``0.35``, so while the fingerprint is
    thin **no draft can be flagged by the scalar at all** — the ceiling is
    unreachable by construction. The per-tell *findings* still fire and are
    still reported (they are not softened), and the draft guard skips a thin
    fingerprint anyway. So a new vault gets findings to read and no off-voice
    reports, which is the intended caution; raising the ceiling is not how to
    change that, lowering the thinness bar is."""

    calibration_fp_floor: float = Field(default=0.05, ge=0.0, le=1.0)
    """Maximum acceptable false-positive rate on the user's own writing
    during calibration. Above this, :func:`calibrate` reports failure."""

    enabled_categories: list[AIStyleCategory] = Field(
        default_factory=_default_enabled_categories,
    )
    """Tell categories the scanner runs. Trimming this disables a whole
    family of detectors without touching the registry. Typed against
    :data:`AIStyleCategory` so a typo in YAML/JSON config is rejected at
    parse time rather than silently producing an empty tell list."""

    category_weights: dict[AIStyleCategory, float] = Field(
        default_factory=_default_category_weights,
    )
    """Per-category weight applied to each feature's divergence when
    ``voice_distance`` combines the diverging families. Mechanical tells are
    down-weighted because they are auto-repaired and should not dominate the
    human-vs-voice score. Only *ratios* matter: each family is weighted
    against the heaviest family in play, so scaling every entry changes
    nothing (#1936)."""

    feature_weights: dict[str, float] = Field(default_factory=dict)
    """Per-``feature_key`` weight overrides. A key present here wins over its
    category weight. Empty by default, and any default a later release adds
    stays in force under a vault's own entries (#1949). Until #1945 the
    default down-weighted ``one_line_fragment_density`` to 0.25, a stopgap a
    vault's own ``feature_weights: {}`` silently erased; signature under-use is
    no longer scored at all (:attr:`ScanReport.signature_gaps
    <creek.generate.ai_style.model.ScanReport.signature_gaps>`), so no family
    needs a weight to keep the owner's own writing under the ceiling.

    **Raising one entry lowers every other family**, because weights are
    taken relative to the heaviest in play: setting
    ``{"ai_vocab_density": 3.0}`` leaves AI vocabulary exactly where it was
    and divides every other family's evidence by three, so a family that
    measured 0.88 contributes 0.29 and stops being able to flag on its own.
    To emphasise a family, lower the others."""

    authorship_weights: dict[str, float] = Field(
        default_factory=_default_authorship_weights,
    )
    """Per-source-platform weight used when aggregating the voice
    fingerprint (FEAT-040.2). Genuinely user-authored sources (journal,
    markdown, substack) are weighted highest; conversation platforms
    (chatgpt, claude) lower, because only their user-turn survives the
    authorship filter and that text is noisier."""

    authorship_default_weight: float = Field(default=0.75, ge=0.0)
    """Weight for a source platform not listed in
    :attr:`authorship_weights`."""

    @field_validator(
        "category_weights",
        "feature_weights",
        "authorship_weights",
        mode="before",
    )
    @classmethod
    def _merge_weight_maps(cls, value: object, info: ValidationInfo) -> object:
        """Lay each configured map over its defaults; see :func:`_over_defaults`."""
        return _over_defaults(cls, info.field_name, value)

    @field_validator(
        "category_weights",
        "feature_weights",
        "authorship_weights",
    )
    @classmethod
    def validate_weight_maps(cls, v: dict[object, float]) -> dict[object, float]:
        """Validate every weight is finite and non-negative.

        Issue #1615. These maps feed the voice fingerprint's weighted
        aggregation, and the three bad values fail in three different
        ways — none of them detectable downstream:

        * ``+inf`` **poisons**: every feature ``rate`` becomes NaN and
          ``save_fingerprint`` writes a literal ``NaN`` token into
          ``voice-fingerprint.json``, which strict JSON parsers reject.
        * ``NaN`` and negative weights are silently *dropped* by
          ``fingerprint.py``'s ``if weight > 0.0`` gate, shrinking the
          corpus with no warning rather than inverting anything.

        ``math.isfinite`` is explicit rather than relying on a range
        check: a range check rejects NaN only as an accident of ``<``
        always being ``False``, which a later refactor can silently lose,
        and it does not reject ``+inf`` at all.

        Zero stays legal — it is the real way to say a source contributes
        nothing to the voice.

        Args:
            v: One weight map to validate.

        Returns:
            The validated map, unchanged.

        Raises:
            ValueError: If any value is NaN, infinite, or negative.
        """
        for key, value in v.items():
            _validate_weight(value, label=f"weight for {key!r}")
        return v

    @field_validator("authorship_default_weight")
    @classmethod
    def validate_authorship_default_weight(cls, v: float) -> float:
        """Validate the scalar fallback weight is finite and non-negative.

        Issue #1615. Its ``ge=0.0`` bound already refuses negatives but
        admits ``+inf``, which is the value that poisons the fingerprint.

        Args:
            v: The default weight.

        Returns:
            The validated weight, unchanged.

        Raises:
            ValueError: If the value is NaN or infinite.
        """
        _validate_weight(v, label="authorship_default_weight")
        return v

    fingerprint_path: str = "00-Creek-Meta/voice-fingerprint.json"
    """Vault-relative path where the voice fingerprint is persisted."""

    prevent_in_prompt: bool = True
    """Master switch for FEAT-040.8 prompt prevention. When ``True`` a
    ``## Voice targets`` preamble (the user's measured voice as positive
    targets plus a personalised avoid-list) is injected into draft prompts.
    Prevention is the primary lever — it is cheaper and more faithful than
    repairing AI-voice after the fact."""

    include_measured_targets: bool = True
    """Whether the preamble states the user's *measured* habits as positive
    targets (e.g. "uses em-dashes freely (~4.2 per 1000 words)"). When
    ``False`` the preamble keeps only the personalised avoid-list. Disabling
    is useful before the fingerprint is trustworthy."""

    preamble_max_chars: int = Field(default=1200, ge=0)
    """Length cap for the injected preamble, in characters. The avoid-list is
    trimmed to fit (the measured targets are always kept) so an overlong
    avoid-list never induces the stilted "evasion" voice we are escaping.
    ``0`` disables the cap."""

    def weight_for(self, *, category: str, feature_key: str) -> float:
        """Resolve the divergence weight for a feature.

        A per-feature override in :attr:`feature_weights` wins; otherwise
        the feature inherits its :attr:`category_weights` entry, defaulting
        to ``1.0`` when the category is unlisted.

        Args:
            category: The tell's category.
            feature_key: The tell's ``feature_key``.

        Returns:
            The weight to apply to this feature's divergence.
        """
        if feature_key in self.feature_weights:
            return self.feature_weights[feature_key]
        # `category` is a plain str (the caller may pass an unknown value);
        # compare against the validated Literal keys without a cast.
        for key, weight in self.category_weights.items():
            if key == category:
                return weight
        return 1.0


class LintConfig(BaseModel):
    """Configuration for ``creek lint`` checks (FEAT-008, FEAT-025).

    Today only the paradox check carries a knob; this class exists so
    additional check-level toggles can land without expanding the
    top-level :class:`CreekConfig` surface.
    """

    paradox_cross_level: bool = False
    """FEAT-025 opt-in for cross-level paradox detection.

    ``False`` (default): the paradox check skips pairs whose
    :attr:`creek.models.Fragment.level` values differ — a paragraph
    contradicting the section it lives inside is rhetorical structure,
    not the contradiction `10-Liminal/Paradoxes/` is for.

    ``True``: restore the pre-FEAT-025 behaviour. Useful when the
    operator wants the cross-level pairs surfaced (e.g. to audit a
    re-atomized vault for splitter mistakes).
    """


class SourcePaths(BaseModel):
    """Source data paths (relative to ``source_drive``)."""

    claude: str = "chatbot-exports/claude/"
    """Claude conversation exports."""

    chatgpt: str = "chatbot-exports/chatgpt/"
    """ChatGPT conversation exports."""

    discord: str = "discord-export/"
    """Discord message exports."""

    gdrive: str = "google-drive-export/"
    """Google Drive staged files."""

    aptitude: str = "projects/aptitude/course-files/"
    """APTITUDE course materials."""

    essays: str = "writing/substack/"
    """Published essays (Substack)."""

    journal: str = "personal/journal/"
    """Personal journal entries."""

    code: str = "projects/"
    """Code project directories."""

    encoding: dict[str, str] = Field(default_factory=dict)
    """Folder or file -> encoding of the CSV files there, e.g. ``iso8859-2``.

    For a source whose encoding the owner knows (#1610). Those files skip
    detection, which cannot tell Czech or Turkish from a Western file. One that
    does not decode is reported and skipped; no other encoding is tried. The
    closest folder wins. Files that are not CSV are not affected.
    """

    @field_validator("encoding")
    @classmethod
    def _validate_encoding(cls, value: dict[str, str]) -> dict[str, str]:
        """Refuse a name Python cannot decode text with (#1610)."""
        for folder, name in value.items():
            try:
                "".encode(name)
            except (LookupError, ValueError) as exc:
                msg = (
                    f"sources.encoding for {folder!r}: {name!r} is not a text "
                    "encoding Python knows. Use a name such as 'iso8859-2', "
                    "'cp1254' or 'utf-8'."
                )
                raise ValueError(msg) from exc
        return value


def _default_privacy_tier_authority() -> dict[str, float]:
    """Default per-privacy-tier voice-authority multipliers.

    ``OPEN`` (publishable, public-facing) work carries the most authority
    over the voice proxy; ``PERSONAL`` is the baseline; ``UNCLASSIFIED`` is
    treated cautiously below baseline; ``INTIMATE`` is ``0.0`` (it is also
    gated out entirely by default).
    """
    return {"open": 1.5, "personal": 1.0, "unclassified": 0.75, "intimate": 0.0}


def _default_representativeness_authority() -> dict[str, float]:
    """Default per-representativeness voice-authority multipliers.

    The owner's own (``self``) and explicitly ``endorsed`` material outrank
    ``aspirational`` (voices they want to grow into) and ``reference``
    (borrowed) material, which keeps its existing near-zero influence.
    """
    return {"self": 1.0, "endorsed": 0.9, "aspirational": 0.6, "reference": 0.3}


def _default_platform_authority() -> dict[str, float]:
    """Default per-``source.platform`` voice-authority multipliers (#633).

    Audience-facing platforms (essays, Substack posts) outrank private ones
    (journals, DMs, chats) so the voice fingerprint is built primarily from how
    the user writes *for an audience* rather than their texting average. Missing
    platforms fall back to ``1.0`` so a new platform never silently zeroes out.
    """
    return {
        "essay": 2.0,
        "substack": 2.0,
        "journal": 0.1,
        "messages": 0.4,
        "discord": 0.4,
        "chatgpt": 0.3,
        "claude": 0.3,
    }


def _default_audience_authority() -> dict[str, float]:
    """Default per-``audience``-axis voice-authority multipliers (#634).

    The primary audience signal once the model has judged the #634 axis
    (#2158): a fragment classified ``audience-facing`` dominates the voice
    fingerprint, ``private`` material is strongly down-weighted, and
    ``mixed`` is neutral at ``1.0``. A fragment no model has judged carries
    no audience and also weighs ``1.0`` (unknown), so such a vault keeps
    relying on the platform heuristic. Missing values fall back to ``1.0``.
    """
    return {"audience-facing": 2.0, "private": 0.1, "mixed": 1.0}


class VoiceAudienceWeightingConfig(BaseModel):
    """Graduated audience-authority weighting for the voice proxy.

    Replaces the historical binary privacy gate with a multiplier so that
    public-facing fragments dominate how drafts sound. The multiplier is the
    product of a per-``privacy_tier`` and a per-``representativeness`` factor;
    it is applied on top of (not in place of) the ``voice_weight`` gate.
    Disabling it makes every authority ``1.0`` — i.e. the pre-weighting ranking.
    """

    enabled: bool = True
    """Master switch; ``False`` makes every fragment's authority ``1.0``."""

    privacy_tier_authority: dict[str, float] = Field(
        default_factory=_default_privacy_tier_authority,
    )
    """Multiplier per ``privacy_tier`` value (missing tiers default to 1.0)."""

    representativeness_authority: dict[str, float] = Field(
        default_factory=_default_representativeness_authority,
    )
    """Multiplier per ``representativeness`` value (missing default to 1.0)."""

    platform_authority: dict[str, float] = Field(
        default_factory=_default_platform_authority,
    )
    """Multiplier per ``source.platform`` (missing platforms default to 1.0).

    The reliable audience signal: audience-facing platforms (essay, substack)
    outweigh private ones (journal, DMs, chat). Used to scope the voice
    fingerprint to audience-facing documents (#633) on top of the
    privacy/representativeness factors."""

    audience_authority: dict[str, float] = Field(
        default_factory=_default_audience_authority,
    )
    """Multiplier per persisted ``audience`` axis (missing default to 1.0).

    The primary audience signal once the #634 classifier has tagged fragments:
    ``audience-facing`` content dominates the fingerprint, ``private`` is
    down-weighted, ``mixed`` stays neutral. Layered on top of the #633
    platform/privacy/representativeness factors so an unclassified vault
    (every fragment ``mixed`` → 1.0) still falls back to the platform
    heuristic, while a classified vault is scoped by the real axis."""

    @field_validator(
        "privacy_tier_authority",
        "representativeness_authority",
        "platform_authority",
        "audience_authority",
        mode="before",
    )
    @classmethod
    def _merge_authority_maps(cls, value: object, info: ValidationInfo) -> object:
        """Lay each configured map over its defaults; see :func:`_over_defaults`."""
        return _over_defaults(cls, info.field_name, value)

    @field_validator(
        "privacy_tier_authority",
        "representativeness_authority",
        "platform_authority",
        "audience_authority",
    )
    @classmethod
    def validate_authorities(cls, v: dict[str, float]) -> dict[str, float]:
        """Validate every authority multiplier is finite and non-negative.

        Issue #1412. These four maps are read straight into the exemplar
        ranking multiplier in ``creek.generate.voice``, and two kinds of
        value break it in different ways. A non-finite one destroys the
        total order the ``sorted`` key depends on, so the chosen exemplars
        vary with the order fragments happen to arrive in. A negative one
        is deterministic but inverts rank, promoting precisely the
        fragments the weighting exists to demote. Neither is detectable
        downstream, so both are refused here, where the offending key can
        still be named.

        ``math.isfinite`` is explicit on purpose rather than relying on
        NaN's comparison semantics to fall out of a range check: a range
        check rejects NaN only as an accident of ``<`` always being
        ``False``, which a later refactor can silently lose.

        Zero stays legal, and deliberately so:
        ``_default_privacy_tier_authority`` ships ``intimate: 0.0`` because
        intimate content is meant to contribute nothing to the voice. Tightening
        this to ``<= 0.0`` would look stricter and would break that design.

        Args:
            v: One authority map to validate.

        Returns:
            The validated map, unchanged.

        Raises:
            ValueError: If any value is NaN, infinite, or negative.
        """
        for key, value in v.items():
            if not math.isfinite(value):
                msg = (
                    f"authority for {key!r} must be a finite number, got "
                    f"{value}; a non-finite multiplier makes exemplar "
                    "ranking depend on input order"
                )
                raise ValueError(msg)
            if value < 0.0:
                msg = (
                    f"authority for {key!r} must be >= 0.0, got {value}; a "
                    "negative multiplier inverts exemplar rank"
                )
                raise ValueError(msg)
        return v


def _default_sync_sources() -> dict[str, bool]:
    """Default per-source enable toggles for ``creek sync`` (#676).

    The journal and Google Drive are the regularly-updated sources enabled
    by default; the rest are present-but-off so an operator opts in per source.
    """
    return {
        "journal": True,
        "gdrive": True,
        "discord": False,
        "chatgpt": False,
        "claude": False,
        "essays": False,
    }


class SyncConfig(BaseModel):
    """Scheduling configuration for ``creek sync`` (#676 / SPEC R3).

    Holds the per-source enable toggles and the two-tier cadence. The cadence
    values are config-tunable (decision #5) and are read by
    :func:`~creek.sync.schedule.render_launchd_plists`,
    :func:`~creek.sync.schedule.render_systemd_units` and
    :func:`~creek.sync.schedule.render_crontab`, which
    ``creek sync --install-schedule launchd|systemd`` writes to disk.
    """

    tier_a_interval_minutes: int = Field(default=30, ge=1)
    """How often the cheap Tier-A pass (pull → incremental ingest → rules
    classify) should run, in minutes (default 30)."""

    tier_b_hour: int = Field(default=3, ge=0, le=23)
    """Local hour (0-23) for the nightly Tier-B pass (LLM classify -> link ->
    index); default 3 (~03:00)."""

    sources: dict[str, bool] = Field(default_factory=_default_sync_sources)
    """Per-source enable toggles; only enabled sources are pulled in Tier A."""

    def enabled_sources(self) -> list[str]:
        """Return the enabled source names in stable (sorted) order."""
        return sorted(name for name, on in self.sources.items() if on)


class DiscordModeToggle(BaseModel):
    """On/off toggle for one Discord ingest mode (#685)."""

    enabled: bool = False
    """Whether this mode is enabled. Opt-in per mode."""


class DiscordSourceConfig(BaseModel):
    """How Discord content reaches the vault — three explicit modes (#685).

    A bot **cannot** read DMs (Discord API limit), so the modes differ by
    coverage and compliance (SPEC R5, decision #3):

    * ``data_package`` — ingest a manually-downloaded Data Package. The clean,
      ToS-compliant fallback; on by default.
    * ``exporter`` — a user-token exporter (DMs + servers). **Off by default**;
      enabling it is a ToS-caveated, opt-in choice.
    * ``bot_capture`` — a bot logging the servers/channels it is in. Clean, but
      cannot see DMs. Off by default.

    Config holds only the mode toggles — the Discord token lives in the
    environment, never here.
    """

    data_package: DiscordModeToggle = Field(
        default_factory=lambda: DiscordModeToggle(enabled=True),
    )
    """The clean Data Package fallback — enabled by default."""

    exporter: DiscordModeToggle = Field(default_factory=DiscordModeToggle)
    """User-token exporter — OFF by default (decision #3); ToS-caveated."""

    exporter_binary: str | None = None
    """Absolute path to the operator-provided user-token exporter binary (#686).

    Non-secret. The exporter is invoked read-only with the Discord token passed
    via the environment only, never on the command line or in this config."""

    exporter_timeout_seconds: int = Field(default=600, ge=1)
    """Hard timeout for the exporter subprocess so a hung binary cannot block
    the run indefinitely (#686)."""

    bot_capture: DiscordModeToggle = Field(default_factory=DiscordModeToggle)
    """Bot message capture for servers/channels — off by default."""

    capture_subpath: str = "discord-capture"
    """Vault-relative dir the bot-capture path writes and Tier-A ingest reads (#687).

    The bot appends ``<capture_subpath>/<channel>/<date>.jsonl`` (relative to the
    vault root) in the lowercase Discord message schema the ``DiscordIngestor``
    already reads; ``creek sync`` reshapes it into the Data-Package layout. Must
    be vault-relative — never absolute, never parent-traversing."""

    @field_validator("exporter_binary")
    @classmethod
    def _validate_exporter_binary(cls, value: str | None) -> str | None:
        """Require an absolute path so the binary resolves predictably (#686)."""
        if value is not None and not Path(value).is_absolute():
            msg = f"exporter_binary must be an absolute path, got {value!r}."
            raise ValueError(msg)
        return value

    @field_validator("capture_subpath")
    @classmethod
    def _validate_capture_subpath(cls, value: str) -> str:
        """Refuse absolute or parent-traversing capture paths — stay in vault (#687)."""
        path = Path(value)
        if path.is_absolute() or ".." in path.parts:
            msg = f"capture_subpath must be vault-relative, got {value!r}."
            raise ValueError(msg)
        return value


_OBSOLETE_TIMEZONE_KEY = "timezone"
"""Config key deleted by #1339, still present in every pre-#1339 vault config.

Creek anchors every timestamp it writes to America/Los_Angeles by ontology
mandate §8.3 (:data:`creek.time.LA_TZ`); the knob had no production reader, and
wiring one would have made fragment ids config-dependent (see
:meth:`CreekConfig._drop_obsolete_timezone`).
"""


class CreekConfig(BaseSettings):
    """Top-level Creek configuration.

    Values are loaded from a YAML file and can be overridden by
    environment variables prefixed with ``CREEK_`` (e.g.
    ``CREEK_VAULT_PATH``, ``CREEK_SOURCE_DRIVE``).
    """

    model_config = SettingsConfigDict(
        env_prefix="CREEK_",
    )

    vault_path: Path = Path()
    """Path to the Obsidian vault root."""

    source_drive: Path = Path()
    """Path to the mounted source drive containing raw exports."""

    llm: LLMRoutingConfig = Field(default_factory=LLMRoutingConfig)
    """Per-stage LLM routing (#642). A legacy flat ``llm`` block is promoted to
    ``default`` by :class:`LLMRoutingConfig`, so existing configs keep working;
    resolve a stage's provider+model via :attr:`model_router`."""

    embeddings: EmbeddingsConfig = Field(default_factory=EmbeddingsConfig)
    """Embedding model settings."""

    ocr: OCRConfig = Field(default_factory=OCRConfig)
    """OCR processing settings."""

    linking: LinkingConfig = Field(default_factory=LinkingConfig)
    """Fragment linking settings."""

    classification: ClassificationConfig = Field(
        default_factory=ClassificationConfig,
    )
    """Classification pipeline settings."""

    context: ContextConfig = Field(default_factory=ContextConfig)
    """Non-user content handling settings."""

    redaction: RedactionConfig = Field(default_factory=RedactionConfig)
    """PII redaction scanner settings."""

    google_drive: GoogleDriveConfig = Field(
        default_factory=GoogleDriveConfig,
    )
    """Google Drive connector settings."""

    cleaning: CleaningConfig = Field(default_factory=CleaningConfig)
    """Data cleaning pipeline settings."""

    compost: CompostConfig = Field(default_factory=CompostConfig)
    """Compost detection settings (FEAT-018: embedding gate + verifier)."""

    lint: LintConfig = Field(default_factory=LintConfig)
    """Lint check toggles (FEAT-008 / FEAT-025)."""

    mining: MiningConfig = Field(default_factory=MiningConfig)
    """Idea-mining thresholds (issue #340)."""

    draft: DraftConfig = Field(default_factory=DraftConfig)
    """Bidirectional grounding-guard thresholds (issue #355)."""

    ai_style: AIStyleConfig = Field(default_factory=AIStyleConfig)
    """AI-style / voice-fidelity thresholds and weights (FEAT-040)."""

    author: AuthorConfig = Field(default_factory=AuthorConfig)
    """Creek Writing Desk author-subsystem settings (FEAT-041)."""

    voice_audience_weighting: VoiceAudienceWeightingConfig = Field(
        default_factory=VoiceAudienceWeightingConfig,
    )
    """Graduated audience-authority weighting for the voice proxy."""

    sources: SourcePaths = Field(default_factory=SourcePaths)
    """Source data path mappings."""

    sync: SyncConfig = Field(default_factory=SyncConfig)
    """Scheduling config for ``creek sync`` — per-source toggles + cadence."""

    discord: DiscordSourceConfig = Field(default_factory=DiscordSourceConfig)
    """Discord ingest mode toggles (data_package | exporter | bot_capture)."""

    @model_validator(mode="before")
    @classmethod
    def _drop_obsolete_timezone(cls, data: object) -> object:
        """Discard the pre-#1339 ``timezone:`` key, loudly (#1339).

        The field was deleted rather than wired: it had no production reader,
        and :func:`creek.ingest.base.generate_fragment_id` hashes
        ``timestamp.isoformat()`` — whose rendered UTC offset changes with the
        zone — so an operator-settable anchor would mint a second id for every
        fragment on re-ingest, reopening the bug #1329 had to migrate vaults
        out of.

        A shim is required because this model forbids extra keys while
        :func:`generate_default_config` dumps the whole model, so every
        ``creek_config.yaml`` ``creek init`` has ever written carries a
        ``timezone:`` line. Without this, deletion would turn every existing
        config into a hard ``ValidationError`` at load. It lives on the model
        rather than in :func:`load_config` because direct construction reaches
        validation without passing through that loader's YAML dict —
        :func:`generate_default_config` builds its own ``CreekConfig()``, and
        the environment-variable settings source populates the model whether or
        not a config file was ever read.

        Exactly one key is removed, by name: ``extra='forbid'`` still rejects
        everything else, so a typo stays a loud error rather than a silent
        no-op.

        Args:
            data: The raw input to validation — a ``dict`` for YAML and
                settings-source loads, but any object at all when a caller
                hands one straight to ``model_validate``.

        Returns:
            *data* unchanged, or a new ``dict`` without the obsolete key.
            Anything that is not a ``dict`` passes straight through, so it
            still fails with pydantic's own ``ValidationError`` rather than
            an ``AttributeError`` raised from inside this validator.
        """
        if not isinstance(data, dict) or _OBSOLETE_TIMEZONE_KEY not in data:
            return data
        logger.warning(
            "Ignoring obsolete `%s` key in your Creek config: it is no longer "
            "a setting. Creek anchors every timestamp it writes to "
            "America/Los_Angeles by design, so the key had no effect and can "
            "be deleted from your config file (issue #1339).",
            _OBSOLETE_TIMEZONE_KEY,
        )
        # A copy, not a pop. As a ``BaseSettings``, this model is handed a
        # dict its settings sources freshly merged, so an in-place ``del``
        # would not actually reach the caller's parsed YAML today — but that
        # is an implementation detail of pydantic-settings, not a promise.
        # Copying keeps the validator side-effect-free regardless.
        remaining = dict(data)
        del remaining[_OBSOLETE_TIMEZONE_KEY]
        return remaining

    def pinned_encodings(self) -> dict[Path, str]:
        """Return ``sources.encoding`` with each folder made absolute (#1610).

        Returns:
            Resolved folder or file to codec name. A relative entry is read
            from ``source_drive``, like every other source path.
        """
        drive = self.source_drive.expanduser()
        return {
            (drive / Path(folder).expanduser()).resolve(): name
            for folder, name in self.sources.encoding.items()
        }

    @cached_property
    def model_router(self) -> "ModelRouter":
        """Return a :class:`~creek.classify.llm.router.ModelRouter` for this run.

        The single resolver every LLM call site uses to map a pipeline stage
        (and, from #647, a fragment tier) to a provider+model. Imported lazily
        to avoid a config<->router import cycle, and cached so the several call
        sites in one command share one router instance.
        """
        from creek.classify.llm.router import ModelRouter

        return ModelRouter(self.llm)


def load_config(
    config_path: Path | None = None,
    *,
    warn_on_missing: bool = True,
) -> CreekConfig:
    """Load configuration from a YAML file with environment variable overrides.

    If *config_path* does not exist, returns a ``CreekConfig`` populated
    entirely from defaults and environment variables and (per ARCH-002)
    emits a ``WARNING`` so the operator knows their data-handling
    decisions are being made by the defaults rather than their own
    config. Pass ``warn_on_missing=False`` to silence the warning when
    the caller has already established that the missing file is
    expected (e.g. ``creek init`` runs before any config exists).

    Args:
        config_path: Path to a ``creek_config.yaml`` file. When ``None``
            (the default), :func:`load_config` consults the
            ``CREEK_CONFIG`` environment variable; if that is unset or
            empty, it falls back to ``creek_config.yaml`` in the
            current directory.
        warn_on_missing: When ``True`` (default), log a WARNING if the
            file does not exist. Suppress for CLI commands that
            legitimately operate in the no-config state.

    Returns:
        A fully-validated ``CreekConfig`` instance.

    Raises:
        FileNotFoundError: When ``CREEK_CONFIG`` is set to a path that
            does not exist. The explicit env var declares intent, so a
            silent fallback to defaults would mask the misconfiguration.
    """
    if config_path is None:
        env_value = os.environ.get(CONFIG_PATH_ENV_VAR, "").strip()
        if env_value:
            config_path = Path(env_value)
            if not config_path.exists():
                msg = (
                    f"{CONFIG_PATH_ENV_VAR} points to {config_path}, "
                    "but no file exists there. Unset the environment "
                    "variable or correct the path."
                )
                raise FileNotFoundError(msg)
        else:
            config_path = CWD_CONFIG_PATH

    if config_path.exists():
        with config_path.open() as f:
            data: dict[str, object] = yaml.safe_load(f) or {}
        return CreekConfig.model_validate(data)

    if warn_on_missing:
        logger.warning(
            "Config file %s not found; running with built-in defaults. "
            "Run `creek init --vault <vault>` to write a starter config, "
            "set %s to an absolute config path, or pass --config <path> "
            "explicitly. Pipeline behaviour (privacy, redaction, "
            "cleaning) depends on this file — silent defaults are "
            "usually not what you want.",
            config_path,
            CONFIG_PATH_ENV_VAR,
        )
    return CreekConfig()


CONFIG_LOAD_FAILURES: Final[tuple[type[Exception], ...]] = (
    OSError,
    ValueError,
    yaml.YAMLError,
)
"""Everything :func:`load_vault_config` raises for a config that cannot load.

- :class:`OSError` — a ``CREEK_CONFIG`` naming a missing file
  (:class:`FileNotFoundError`), or a file the process cannot read.
- :class:`ValueError` — a document the schema rejects: every
  :class:`pydantic.ValidationError` *is* a ``ValueError``.
- :class:`yaml.YAMLError` — a document YAML cannot parse. It is **not** a
  ``ValueError``, so a ``(OSError, ValueError)`` catch lets it escape; that gap
  is #2097, and #2091 before it.

Every message names something an MCP client or ``/v1`` caller must not be
handed: the stale path, the parser's quoted snippet of the file, or the
forbidden key and its value. A surface that catches this tuple therefore
refuses by the exception's *type name* alone (#2096).

Defined here rather than in :mod:`creek_mcp` because both of its layers need
it and neither may import the other: :mod:`creek_mcp.tools` must not reach up
into the HTTP adapter :mod:`creek_mcp.httpapi`, and this module sits below
both.
"""


def load_vault_config(
    vault: Path | None,
    *,
    explicit: Path | None = None,
    warn_on_missing: bool = False,
) -> CreekConfig:
    """Load the configuration belonging to *vault* (#1409).

    The single spelling of "resolve this vault's config". Every consumer that
    acts *on a named vault* must use it, because the alternative —
    ``load_config()`` with no argument — silently reads
    ``creek_config.yaml`` relative to the **process's current working
    directory** and never opens ``<vault>/00-Creek-Meta/creek_config.yaml``.
    Nothing raises and nothing logs when that happens: the caller simply
    proceeds with built-in defaults while reporting success, which is how the
    defect in #1409 spread to eleven call sites unnoticed.

    Precedence is :func:`resolve_config_path`'s, unchanged and deliberate:
    ``explicit`` beats ``CREEK_CONFIG`` beats the vault's own file. In
    particular ``CREEK_CONFIG`` still wins over the vault (#1313 examined that
    ordering and left it alone), so a subprocess handed the variable keeps
    behaving as its parent intended.

    Neither a stale nor a malformed vault config is swallowed here. A key the
    schema forbids raises ``pydantic.ValidationError``, a document YAML cannot
    parse raises ``yaml.YAMLError`` and a dangling ``CREEK_CONFIG`` raises
    ``FileNotFoundError``; callers that have a reason to continue anyway catch
    :data:`CONFIG_LOAD_FAILURES` at their own level. Silent fallback is the
    exact failure class this function exists to end.

    The one thing it cannot fix is a vault with no config file at all: that
    still falls through to :func:`load_config`'s cwd default and then to
    built-in defaults. ``warn_on_missing`` defaults to ``False`` because most
    callers are library surfaces (MCP tools, agents) with no operator console
    to warn at; the CLI wrappers that do have one keep passing ``True``.

    Args:
        vault: Vault root to resolve against, or ``None`` when the caller
            genuinely has no vault (several CLI commands take no ``--vault``).
        explicit: Operator-supplied config path, e.g. a ``--config`` flag.
        warn_on_missing: Log a WARNING when no config file is found anywhere.

    Returns:
        The vault's fully-validated ``CreekConfig``.

    Raises:
        FileNotFoundError: When ``CREEK_CONFIG`` names a missing path.
        pydantic.ValidationError: When the document fails the schema.
        yaml.YAMLError: When the document does not parse.
    """
    return load_config(
        resolve_config_path(vault, explicit),
        warn_on_missing=warn_on_missing,
    )


_ANTHROPIC_CONSENT_NOTE: str = """\
# -----------------------------------------------------------------------------
# Anthropic cloud classification (opt-in) -- issue #320
# -----------------------------------------------------------------------------
# Switching ``llm.provider`` below to ``anthropic`` enables cloud-based
# classification. Fragment content will be sent to Anthropic's servers,
# so the provider refuses to start unless TWO environment variables are
# set explicitly:
#
#   export ANTHROPIC_API_KEY=sk-ant-...        # your API key
#   export CREEK_ANTHROPIC_CONSENT=1           # consent to data egress
#
# Without ``CREEK_ANTHROPIC_CONSENT`` the ``creek classify --method llm``
# run will abort before iterating any fragments. The default provider
# (``ollama``) is fully local and needs neither variable.
# -----------------------------------------------------------------------------
"""
"""Operator-facing notice prepended to generated configs.

Discoverability is the whole point: fresh users who flip
``llm.provider`` to ``anthropic`` should learn about the
``CREEK_ANTHROPIC_CONSENT`` gate from the config file itself rather
than from a runtime failure mid-classify. The block is YAML-comment-
only so it survives a round-trip through ``yaml.safe_load`` without
introducing any new keys (issue #320).
"""


def generate_default_config(
    output_path: Path,
    *,
    vault_path: Path | None = None,
) -> None:
    """Generate a default ``creek_config.yaml`` file.

    Serialises the default ``CreekConfig`` to YAML and writes it to
    *output_path*, providing a starting template that users can customise.

    The output is prefixed with :data:`_ANTHROPIC_CONSENT_NOTE` so a
    first-time user sees the ``CREEK_ANTHROPIC_CONSENT`` requirement
    before flipping ``llm.provider`` to ``anthropic`` (issue #320).

    Args:
        output_path: Destination file path for the generated YAML.
        vault_path: Explicit vault root to persist in the generated config.
            ``None`` preserves the CLI's historical current-directory default.
    """
    config = CreekConfig() if vault_path is None else CreekConfig(vault_path=vault_path)
    data: dict[str, object] = config.model_dump(mode="json")
    with output_path.open("w") as f:
        f.write(_ANTHROPIC_CONSENT_NOTE)
        yaml.dump(data, f, default_flow_style=False, sort_keys=False)
