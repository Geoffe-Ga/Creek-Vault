# creek-tools

`creek-tools` is the engine behind **Creek**. It takes your personal data — chat exports, documents, notes, screenshots — scrubs out secrets and personal details, sorts each piece by [APTITUDE frequency and Wavelength phase](../docs/Ontology/creek_ontology_agent_prompt.md), connects the pieces that belong together, and writes it all into an Obsidian vault you can actually wander through.

The pipeline is **local-first by default**: classification uses Ollama, embeddings use sentence-transformers, and no content leaves your machine unless you explicitly opt in to a cloud provider.

> Detailed task guides live under [`docs/`](docs/). This README is the entry point — install, run your first pipeline, and skim the command reference.

---

## Install

To use Creek, install a numbered release with one command: see
[getting started](docs/getting-started.md#1-install). `creek doctor` checks the
result.

To work on Creek, install from a clone. `creek-tools` requires
**Python ≥ 3.11.5**. From the repository root:

```bash
cd creek-tools
pip install -e .
```

Optional dependencies are imported lazily, so you only need to install the ones whose source types you actually ingest:

| Source type            | Optional dependency          |
|------------------------|------------------------------|
| `.docx` / `.pdf`       | `python-docx`, `pdfminer.six`|
| `.xlsx`                | `openpyxl`                   |
| `.pptx`                | `python-pptx`                |
| Image OCR              | `pytesseract`, `pdf2image`, system-level `tesseract` and `poppler` |
| Google Drive           | `google-api-python-client`, `google-auth-oauthlib` |
| Embeddings — local model | `sentence-transformers` plus the cache stack below (the `[embeddings]` extra) |
| Embeddings — cache / bulk link pass | `numpy`, `pyarrow` (the `[embeddings-cache]` extra; the managed image ships it without the local model) |
| LLM classification — Anthropic | `anthropic` (the `[anthropic]` extra) |
| LLM classification — OpenAI    | `openai` (the `[openai]` extra) |
| LLM classification — Gemini    | `google-genai` (the `[gemini]` extra) |
| LLM classification — local     | Ollama running locally — no extra, no key |

The cloud LLM backend is selectable — see [LLM providers](#llm-providers) below. `[all]` (and therefore `[dev]`) pulls in every cloud extra so the test suite can mock each SDK.

To install everything required for development plus the full quality toolchain:

```bash
./scripts/dev-setup.sh          # uv sync --all-extras + pre-commit install
```

The setup script wraps the canonical install path (`uv sync --all-extras` against the pinned `uv.lock`) and installs the pre-commit hooks. If you prefer plain pip:

```bash
pip install -e '.[dev]'         # `[dev]` includes `[all]`, so this is self-contained
pre-commit install
```

Either path produces an environment whose `./scripts/check-all.sh` matches CI on the same commit.

---

## Quickstart

```bash
# 0. Create your vault somewhere OUTSIDE this repo.
creek init --vault ~/Obsidian/Creek-Vault

# 1. Scan for secrets before anything else.
creek redact --scan --source ~/exports --report

# 2. Apply redactions (rewrites source files in place — no undo; back up first).
creek redact --apply --source ~/exports --dry-run    # preview
creek redact --apply --source ~/exports              # commit

# 3. Run the full pipeline (redact -> ingest -> classify -> link -> index).
creek process --source ~/exports --vault ~/Obsidian/Creek-Vault

# Or run individual stages:
creek ingest   --type chatgpt  --input ~/exports/chatgpt --vault ~/Obsidian/Creek-Vault
creek classify --vault ~/Obsidian/Creek-Vault --method llm
creek link     --vault ~/Obsidian/Creek-Vault --method embeddings
creek report   --type wavelength --period weekly --vault ~/Obsidian/Creek-Vault
```

Every command is also documented under [`docs/`](docs/) with end-to-end examples.

Running Creek on a server, for yourself or for other people? See
[Hosting Creek for others](#hosting-creek-for-others) under Development.

---

## Command reference

`creek` is a [Typer](https://typer.tiangolo.com) CLI. The tables below cover the core commands; run `creek --help` for the full list and `creek <command> --help` for each command's options.

### Pipeline

| Command | Purpose | Doc |
|---------|---------|-----|
| `creek doctor`   | Check the install, and with `--vault` the vault, its settings, the AI model, and whether an assistant can start Creek. Says how to fix what doesn't work. | [getting-started](docs/getting-started.md#1-install) |
| `creek process`  | Run the full pipeline (redact → ingest → classify → link → index) on a source directory. | [getting-started](docs/getting-started.md) |
| `creek ingest`   | Run a single ingestor against an input path. Pick the source type with `--type` (`chatgpt`, `claude`, `code`, `discord`, `document`, `generic`, `image`, `markdown`, `presentation`, `spreadsheet`, `substack`). | [ingestion](docs/ingestion.md) |
| `creek gdrive`   | Read-only Google Drive downloader. Mirrors files into a staging directory; subsequent runs are incremental. | [ingestion](docs/ingestion.md#google-drive) |

### Privacy & safety

| Command | Purpose | Doc |
|---------|---------|-----|
| `creek redact --scan`   | Scan a source for secrets, API keys, and PII. Prints a report; writes no files. | [redaction](docs/redaction.md) |
| `creek redact --apply`  | Re-scan and rewrite matches in source files in place. No undo. Supports `--dry-run` and `--yes`. | [redaction](docs/redaction.md) |
| `creek redact --review` | Render the review queue for a vault. | [redaction](docs/redaction.md) |
| `creek purge fragment`  | Delete a fragment and scrub every reference (right-to-be-forgotten). | [cleaning-and-purge](docs/cleaning-and-purge.md) |
| `creek purge source`    | Delete every fragment ingested from a given source. | [cleaning-and-purge](docs/cleaning-and-purge.md) |
| `creek purge classifications` | Reset every fragment's classification fields to `unclassified`. | [cleaning-and-purge](docs/cleaning-and-purge.md) |
| `creek purge daterange` | Delete fragments created within a date range. | [cleaning-and-purge](docs/cleaning-and-purge.md) |
| `creek purge redact-report` | Show lines of a kept state, lint or review report that name an erased note; `--apply` redacts them. | [cleaning-and-purge](docs/cleaning-and-purge.md#creek-purge-redact-report) |
| `creek purge vault`     | Nuclear option: destroy every fragment, thread, and eddy. Refuses non-interactive use unless `--force-non-interactive`; otherwise prompts for the absolute vault path. | [cleaning-and-purge](docs/cleaning-and-purge.md) |
| `creek gdrive --revoke` | Revoke the cached Google Drive OAuth token (best-effort remote revoke + secure local erase). | [configuration](docs/configuration.md#google_drive) |

### Analysis

| Command | Purpose | Doc |
|---------|---------|-----|
| `creek classify` | Classify vault fragments with the configured model (`--method llm`, the only method; there is no keyword fallback). | [classification](docs/classification.md) |
| `creek link`     | Run one linker stage: `embeddings` (resonances), `threads`, or `eddies`. | [linking](docs/linking.md) |
| `creek report`   | Generate vault-state reports (`--type wavelength` with a weekly/monthly `--period`, plus tags, voice, decisions, paradox, synchronicity, and others). | [generation](docs/generation.md#reports) |
| `creek review`   | Interactive review queue for fragments that need human attention. | [classification](docs/classification.md#review-queue) |

### Generation

| Command | Purpose | Doc |
|---------|---------|-----|
| `creek skills generate` | Generate the **Voice Skill Tree** under `<vault>/creek-skills/` (one `SKILL.md` per frequency, phase, mode, register, plus thread/eddy/meta skills). Previously `creek skills`; see [`CHANGELOG.md`](CHANGELOG.md) for the FEAT-019 rename. | [generation](docs/generation.md#voice-skill-tree) |
| `creek skills sync` | Re-deploy the canonical schema-skill tree and medium contracts from `creek-tools/creek/templates/skills/` into `<vault>/00-Creek-Meta/Skills/` (including `mediums/*.MEDIUM.md`). Won't overwrite a built-in skill or medium file you've edited unless you pass `--force` — and even then it keeps your version next to it as `<name>.bak`. Files you wrote yourself are left alone. | [generation](docs/generation.md#voice-skill-tree) |
| `creek mine`     | Mine blog/essay seed ideas from the vault using four discovery strategies (liminal cross-eddy, thread terminus, resonance chain, wavelength-phase window). | [generation](docs/generation.md#mining) |
| `creek draft`    | Draft an essay from a mined idea, in your voice. Saves to `07-Voice/Drafts/` along with a note of which fragments it drew on. | [generation](docs/generation.md#drafting) |
| `creek mission`  | Draft your personal mission statement and values, in your voice, from your own fragments. Saves to `07-Voice/Mission/` and prints a title and Markdown body ready to paste into Reconcile's Personal page. | [generation](docs/generation.md#mission-and-values-for-reconcile) |

### Vault hygiene

| Command | Purpose | Doc |
|---------|---------|-----|
| `creek clean orphans`       | Identify fragments with zero links after N days. | [cleaning-and-purge](docs/cleaning-and-purge.md) |
| `creek clean stale-reviews` | Find review queue items older than N days. | [cleaning-and-purge](docs/cleaning-and-purge.md) |
| `creek clean broken-links`  | Scan the vault for wiki-links pointing to nonexistent files. | [cleaning-and-purge](docs/cleaning-and-purge.md) |
| `creek clean duplicates`    | Run the dedup sweep and emit a review report. | [cleaning-and-purge](docs/cleaning-and-purge.md) |
| `creek clean report`        | Summary statistics on vault health. | [cleaning-and-purge](docs/cleaning-and-purge.md) |
| `creek archive-superseded`  | List the thread and eddy pages a later link pass replaced; `--apply` moves them to `00-Creek-Meta/Archive/`. | [cleaning-and-purge](docs/cleaning-and-purge.md#archiving-superseded-pages) |

---

## Security

Creek is **local-first** but **not encrypted at rest**. Vault content,
the embedding cache, and the Google Drive OAuth token are plaintext
on disk; the only filesystem-level defence is the `0o600` mode on the
OAuth token. If you're trusting Creek with intimate journal content,
read the threat model below before doing anything else.

- **[`docs/security/threat-model.md`](docs/security/threat-model.md)** — what
  Creek protects against, what it doesn't, and the explicit non-goals.
- **Audit log** — `<vault>/00-Creek-Meta/audit/` records every purge,
  redaction-apply, and privacy-tier override in append-only JSONL with
  a sha256 hash chain, so edits to past entries are detectable.
- **Hygiene tldr:** enable disk encryption (FileVault / LUKS), keep
  the vault out of cloud-sync directories, run
  `creek gdrive --revoke` after any token exposure, and prefer
  `creek redact --scan` before importing any third-party content.

## Configuration

`creek-tools` is configured via Pydantic models defined in [`creek/config.py`](creek/config.py). The active configuration lives in `<vault>/00-Creek-Meta/creek_config.yaml` and can be edited by hand. Every section maps directly to a `BaseModel` you can find in `config.py`:

| Section | Class | What it controls |
|---------|-------|------------------|
| `llm`            | `LLMRoutingConfig`     | Per-stage provider+model routing (`default` / `classification` / `generation` / `frontend` + a `writing_desk` role map), or a legacy flat `LLMConfig` block. See [LLM providers](#llm-providers). |
| `embeddings`     | `EmbeddingsConfig`     | Sentence-transformer model, similarity thresholds. |
| `ocr`            | `OCRConfig`            | Tesseract path, languages, PSM mode. |
| `linking`        | `LinkingConfig`        | Thread/eddy thresholds, message-stream segmentation, and the cluster-size guardrail. See [ADR-0008](docs/architecture/ADR/0008-bounding-cluster-degeneration-in-message-streams.md). |
| `classification` | `ClassificationConfig` | Auto-classify sources and review-required sources. |
| `context`        | `ContextConfig`        | How non-user content (others' messages, collaborative docs) is handled. |
| `redaction`      | `RedactionConfig`      | Pattern enable list, exclusion globs, allow-list. |
| `google_drive`   | `GoogleDriveConfig`    | OAuth token cache, scopes, staging directory. |
| `cleaning`       | `CleaningConfig`       | Per-source filters (Discord, ChatGPT, Drive, Markdown) plus `validation`, `quality`, `deduplication`, `hygiene` sub-sections. |

See [`docs/configuration.md`](docs/configuration.md) for the full schema with examples.

### LLM providers

The cloud LLM backend is selectable via `llm.provider` in `creek_config.yaml`. The default `ollama` runs fully locally and needs no key or consent. Each cloud provider's **API key is read from the environment by its SDK** — it must **never** be written into `creek_config.yaml`, committed to the repo, or logged. Cloud egress additionally requires explicit consent (Ollama is exempt).

| Provider | `llm.provider` | Env key | Cloud-egress consent |
|---|---|---|---|
| Ollama (local) | `ollama` | — | not required |
| Anthropic | `anthropic` | `ANTHROPIC_API_KEY` | `CREEK_CLOUD_CONSENT=1` |
| OpenAI | `openai` | `OPENAI_API_KEY` (+ optional `OPENAI_BASE_URL`, or `llm.api_base`) | `CREEK_CLOUD_CONSENT=1` |
| Gemini | `gemini` | `GOOGLE_API_KEY` or `GEMINI_API_KEY` | `CREEK_CLOUD_CONSENT=1` |
| GPU-CC enclave | `enclave` | — (attestation config, not a key) | not required (attested) |
| Shared inference pool | `pool` | — (`CREEK_POOL_URL`, Machine env, not a key) | not required (not cloud) |

`CREEK_CLOUD_CONSENT=1` (also accepts `true` / `yes`) acknowledges that fragment content leaves the device; the legacy `CREEK_ANTHROPIC_CONSENT` is still honored as an alias. `llm.api_base` is OpenAI-specific (an OpenAI-compatible gateway); other providers ignore it. Install the matching optional extra (`[openai]` / `[gemini]`) for the cloud SDKs — see [Install](#install).

**BYOK (bring your own key).** Any stage can point at a **user-supplied** provider key with `llm.<stage>.api_key_env` — the **name** of an environment variable holding the key (e.g. `CREEK_BYOK_ANTHROPIC_KEY`), never the key value. This lets a user run the `generation` stage on their own Anthropic/OpenAI/Gemini subscription instead of an operator key; the key stays in the environment and is passed straight to the SDK (never persisted in config or logged). Cloud-consent still applies, and BYOK does **not** relax the tier gate — INTIMATE fragments are still redirected to a local/enclave provider by the `ModelRouter` chokepoint before any key is read. Omit `api_key_env` to use the provider's default env var (unchanged).

**Attested GPU-CC enclave (`enclave`).** An operator-run confidential-compute endpoint that gets GPU-quality output for the most private tier. It is classified `is_cloud=False` — and so is INTIMATE-eligible — because it **cryptographically verifies remote attestation before every completion**, and fails closed otherwise. Configure it (none of these is a secret — the pubkey is a *public* key) with `llm.enclave_url` (must be `https://`), `llm.enclave_expected_measurement` (the expected enclave image), and `llm.enclave_attestation_pubkey` (the hex Ed25519 **public** trust-root key). Each call challenges the enclave with a fresh nonce and requires an Ed25519 signature over `measurement || nonce` that validates under the configured public key — an impersonator without the private key, a replayed quote, a non-TLS URL, or a measurement mismatch all refuse and send nothing. The trust model and its boundaries (operator-provisioned root key, not yet a full vendor certificate chain) are recorded in [ADR-0006](docs/architecture/ADR/0006-enclave-attestation-trust-model.md).

**Shared confidential inference pool (`pool`).** A managed vault ships no inference runtime and a 1 GB Machine cannot hold a model, so OPEN and PERSONAL inference routes to one shared, vendor-attested pool instead ([ADR-0016](docs/architecture/ADR/0016-shared-confidential-warm-inference-pool.md), #1894). Like the enclave it is `is_cloud=False` — no operator key is involved and no consent variable is read — but **unlike** the enclave it is *not* INTIMATE-eligible: ADR-0016 Decision 5 keeps INTIMATE content inside the vault process under either implementation, so the `ModelRouter` chokepoint forces it local or refuses before any dial. There is nothing to configure in `creek_config.yaml`, deliberately: the destination is `CREEK_POOL_URL`, read from the Machine environment and settable from no vault config, and it is the only destination the vault dials beyond loopback. Requests go through `creek/classify/llm/pool_boundary.py` with a 1 s connect and 12 s request timeout, never beyond the vault request's remaining budget, **no retries** and no second destination. The pool is pinned to the same model-package manifest the local runtime uses, by `model_name` and `runtime_inventory_digest`, and a pool reporting any other identity is refused before a prompt is sent; `creek-container-health --check pool` reports that identity and never asks the pool to generate.

The architectural decision to keep creek-tools' and CrawDad's provider abstractions decoupled is recorded in [ADR-0003](docs/architecture/ADR/0003-decoupled-provider-abstractions.md).

#### Per-stage model routing

The `llm` block routes **different pipeline stages to different backends in one run**. It accepts two shapes:

- **Legacy flat block** — `{ provider, model, … }` — still valid; it is promoted to the `default` stage, so every stage uses it (pre-routing behaviour, unchanged).
- **Per-stage map** — a `default` plus optional `classification` / `generation` / `frontend` overrides and a `writing_desk` role map. Unset stages fall back to `default`.

```yaml
llm:
  default:        { provider: ollama,    model: <local-model> }  # fallback for any unset stage
  classification: { provider: ollama,    model: <local-model> }  # local, Intimate-safe
  generation:     { provider: anthropic, model: <cloud-model> }
  frontend:       { provider: ollama,    model: <local-model> }  # accepted by the schema; no pipeline stage reads it
  writing_desk:                                                  # Writing Desk subagent roles
    outliner:          { provider: ollama,    model: <local-model> }
    voice_drafter:     { provider: anthropic, model: <cloud-model> }
    voice_line_editor: { provider: anthropic, model: <cloud-model> }  # the 2nd voice role
```

Stage and role routing is centralised in `ModelRouter` (`creek/classify/llm/router.py`): a stage resolves to its own config or the `default`; a Writing Desk role resolves role → `generation` → `default`. The voice-role `voice_model` model-id override (below) is applied separately by `AuthorLLMClient.for_role()` (`creek/author/client.py`). Keys remain environment-only — never put an API key in any stage.

**Intimate-tier fragments never reach a cloud provider.** This is enforced at the single `ModelRouter` chokepoint: when an `Intimate` fragment would route to a cloud provider, it is **redirected to the local `default`** (with a `WARNING` for the audit trail); if even `default` is a cloud provider, the run **fails loudly** with `IntimateRoutingError` rather than egressing intimate content. The cloud-consent preflight likewise checks **every** stage, so a cloud provider configured for any stage requires `CREEK_CLOUD_CONSENT=1`.

For the Writing Desk voice roles (`voice_drafter` / `voice_line_editor`), an explicit `writing_desk` entry wins; otherwise the legacy `author.voice_model` fills the model id; otherwise the `generation` model stands.

**Migration.** No action is required — a flat `llm: { provider, model }` block keeps working as the `default`. To route per-stage, replace it with the map above. Environment override uses the JSON-string form (e.g. `CREEK_LLM='{"generation":{"provider":"anthropic"}}'`); the dotted `CREEK_LLM__PROVIDER` form is not wired (no `env_nested_delimiter`), so a flat `CREEK_LLM='{"provider":"anthropic"}'` is the supported flat override and is promoted to `default`.

**Embeddings are deliberately not provider-swappable.** `llm.provider` selects the *completion* backend only; on a local install the resonance/linking path embeds locally via sentence-transformers (`embeddings.model`), so vault text never leaves the device for linking and the vector index stays stable. The decision and its reopening criteria are recorded in [ADR-0004](docs/architecture/ADR/0004-embeddings-stay-local.md); the one exception, managed vaults that ship no local model and embed through the attested pool, is [ADR-0018](docs/architecture/ADR/0018-attested-pool-embeddings-for-managed-vaults.md).

**Provider capability notes.** The abstraction normalizes text, stop reason, and usage — three behaviors intentionally remain per-provider:

- **Rate limits**: a vendor 429 surfaces with the server's `Retry-After` hint preserved (never request state), and the classifier's retry loop honors it instead of retrying on the fixed delay.
- **Prompt caching** (cost asymmetry): Anthropic gets an explicit ephemeral `cache_control` block on the static system prefix; OpenAI relies on its vendor-side automatic prompt caching; Gemini sends the prefix plain (no explicit caching wired). Repeated static prefixes therefore bill differently per provider.
- **Streaming**: the abstraction is non-streaming by design — fine for batch classification and current consumers; a token-streaming UX would need a protocol extension.

**Live smoke test (model onboarding).** Unit tests mock every vendor SDK, so a model id is only proven by a real call. With the provider's key (and consent) in the env, one command makes a single tiny live request and asserts the normalized round-trip:

```bash
./scripts/test.sh --live -k openai                                  # smoke the provider's default model
CREEK_SMOKE_MODEL=some-new-model ./scripts/test.sh --live -k gemini # smoke a candidate model id
```

Each smoke skips cleanly when its key is absent, and the `live` marker keeps them out of the default test selection and CI entirely — CI holds no provider credentials, and a merge gate that depends on a paid third-party API is a flaky gate.

---

## Source platforms

The ingestion pipeline registers these `Ingestor`s, plus a read-only Google Drive downloader that routes mirrored files back through the matching ingestor:

`claude`, `chatgpt`, `discord`, `code`, `document` (.docx / .pdf / .html / .txt), `markdown`, `spreadsheet` (.xlsx / .csv), `presentation` (.pptx), `image` (with OCR), `substack` (newsletter exports), and `generic` (fallback for unknown text).

`gdrive` is a downloader, not an ingestor — it stages files locally and dispatches each one to the appropriate ingestor by extension. The `other` enum value on `SourcePlatform` is what the `generic` fallback ingestor writes, and it also covers downstream consumers (e.g. fragments synthesised from praxes).

Each ingestor follows the same four-stage contract — `discover` → `parse` → `convert_to_markdown` → `generate_frontmatter` — and writes one fragment per logical unit (per chat thread, per sheet, per slide deck, per file). See [`docs/ingestion.md`](docs/ingestion.md) for which is right for which export.

`tests/test_ingest_registry.py` pins the registered set, so any change to `INGESTOR_REGISTRY` fails until this list is updated alongside it.

---

## Development

All quality gates run from `creek-tools/` via the project scripts:

```bash
./scripts/check-all.sh          # Run every quality gate — see scripts/check-all.sh for the list, in order
./scripts/fix-all.sh             # Auto-fix lint + format
./scripts/test.sh                # Unit tests (default)
./scripts/test.sh --integration  # Hermetic cross-component lane (blocking in CI)
./scripts/test.sh --e2e          # Hermetic end-to-end lane (blocking in CI)
./scripts/test.sh --live         # Live API/service smokes (needs keys; not in CI)
./scripts/test.sh --all          # Every lane, live smokes included
./scripts/test.sh --coverage     # With coverage report
./scripts/lint.sh --fix          # Ruff lint with auto-fix
./scripts/format.sh --check      # Format check
./scripts/typecheck.sh           # MyPy strict
./scripts/security.sh            # Bandit + pip-audit
./scripts/complexity.sh          # Radon / Xenon
```

Quality thresholds are non-negotiable — see [`CLAUDE.md`](CLAUDE.md) for the full standards. Workflow is TDD-first with a 4-gate flow (tests → local → CI → review LGTM).

### Hosting Creek for others

- Hosting Creek for one person on a server? The [container runtime guide](docs/container-runtime.md) covers it: first boot, what survives a restart, one volume per vault, mounted secrets, and health checks.
- Operators running Creek for other people: see the [provisioning guide](docs/provisioning-control-plane.md). Its versioned [OpenAPI contract](docs/contracts/provisioning-v1/openapi.json) defines a provider-managed ordinary-Fly custody mode and direct activation while keeping provider work and one-time credential handoff outside the browser-facing job API. The [retired key-ceremony contract](docs/contracts/provisioning-v1/key-ceremony.md) is kept only as a historical interoperability record.

---

## License

MIT. See [`LICENSE`](../LICENSE).
