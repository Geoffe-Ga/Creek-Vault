# Creek

Creek turns the personal data you already have — chat exports, documents,
notes, screenshots, messages — into a linked [Obsidian](https://obsidian.md/)
vault. It scrubs secrets first, sorts each piece along the
[Creek Ontology](docs/Ontology/creek_ontology_agent_prompt.md) (APTITUDE
frequency, Archetypal Wavelength phase, mode, register, privacy tier), finds
the connections between pieces, and writes new material in your own voice from
what is there.

Creek is a Python toolchain with four ways in:

- **`creek`** — the command-line pipeline that builds and maintains a vault.
- **`creek-tools-mcp`** — an MCP server that exposes the same operations to
  agents, with privacy-tier enforcement and audit logging at one boundary.
- **`creek-tools-api`** — the authenticated `/v1` HTTP/JSON application API,
  calling the same tool functions as the MCP server.
- **CrawDad** — a Discord bot that answers in your voice from your vault,
  talking to the vault through `creek-tools-mcp`.

## What it does

The pipeline (`creek process`) runs redact → ingest → classify → link → index;
each stage is also its own command.

1. **Redaction** (`creek redact`) — regex-pattern scanning for secrets, API
   keys, and PII, with a scan report, an in-place apply, and a review queue.
   `creek process` stops before ingesting if unresolved matches remain.
2. **Ingestion** (`creek ingest`) — reads Claude and ChatGPT exports, Discord,
   markdown, documents (DOCX/PDF/HTML/TXT), spreadsheets (XLSX/CSV),
   presentations (PPTX), code repositories, images (via OCR), Substack
   exports, and a generic text fallback. `creek gdrive` is a read-only Google
   Drive downloader that stages files for those ingestors. Each unit becomes a
   markdown fragment with YAML frontmatter.
3. **Classification** (`creek classify`) — the configured model tags each
   fragment by frequency, phase, mode, register, and privacy tier. There is no
   keyword fallback: with no reachable model, fragments stay unclassified.
4. **Linking** (`creek link`) — embedding similarity produces resonances
   between fragments; threads follow a subject over time; eddies are clusters
   where a topic keeps pooling.
5. **Generation** — index notes (`creek index`), reports (`creek report`,
   including weekly/monthly wavelength reports), compiled thread/eddy pages
   (`creek compile`), the Voice Skill Tree (`creek skills generate`), essay
   idea mining (`creek mine`), skill-stack essay drafting (`creek draft`), and
   the Writing Desk (`creek author`).

Around the pipeline: `creek sync` re-runs ingest on a schedule, `creek fill`
runs the post-classification population steps in order, `creek lint` and
`creek clean` check vault hygiene, `creek review` walks the review queue,
`creek save` files an answer back into the vault, and `creek purge` handles
deletion. Run `creek --help` for the full command list.

## Key capabilities

- **Local-first by default.** The default model provider is a local Ollama
  instance, and local embeddings use `sentence-transformers`. Cloud providers
  (Anthropic, OpenAI, Gemini) are opt-in and require an explicit
  cloud-egress consent variable; see
  [LLM providers](creek-tools/README.md#llm-providers).
- **Privacy tiers.** Fragments carry an `open`, `personal`, or `intimate`
  tier. Intimate fragments are never routed to a cloud provider. Mining,
  drafting, reports, and MCP queries filter by tier, and any elevated tier
  override is recorded in a hash-chained audit log.
- **Per-source consent.** The first ingest of each source asks for explicit
  consent and records it in
  `00-Creek-Meta/Processing-Log/consent-log.json`.
- **Right to be forgotten.** `creek purge` deletes a fragment, a source, a
  date range, or the whole vault, and scrubs what pointed at it: wiki-links,
  fragment-ID mentions in frontmatter and bodies, embedding-cache rows, and
  any intimate-body stub under `10-Liminal/Compost/intimate-stubs/`. Each purge
  is recorded in a tamper-evident (hash-chained) audit log.
- **Safe to re-run.** Fragment IDs are deterministic and an ingest ledger
  tracks what has been seen, so re-ingesting the same export does not create
  duplicates.
- **Voice-aware generation.** The Voice Skill Tree, idea miner, drafter, and
  Writing Desk compose new writing in your style from your own fragments, with
  provenance recorded in each draft's frontmatter.

## Repository layout

This repository holds the toolchain and the canonical reference material.
Your vault lives elsewhere on disk and is never checked in.

```text
Creek-Vault/
├── creek-tools/                 # Python package: creek CLI, creek_mcp (MCP server, /v1 API, provisioning)
│   └── creek/templates/         # Canonical vault scaffold, schema skills, AGENTS.md
├── crawdad/                     # CrawDad Discord bot
├── docs/
│   ├── Ontology/                # Creek Ontology specification
│   ├── contracts/adepthood-v1/  # Published /v1 contract bundle
│   └── decisions/               # Cross-repo decision records
├── claude-desktop/              # Claude Desktop extension: a manifest and a launcher
├── deploy/fly-pilot/            # Fly managed-vault pilot deploy template and script
├── install.sh                   # One-command installer for a numbered release
├── Dockerfile                   # Single-vault creek-tools-api container
├── Dockerfile.control-plane     # Managed-vault provisioning control plane
└── CLAUDE.md                    # Repository guidance for coding agents
```

`creek init` scaffolds a vault with this top-level layout:

```text
<vault>/
├── 00-Creek-Meta/       # Ontology copy, schema skills, config, logs, state
├── 01-Fragments/        # Atomic content units
├── 02-Threads/          # Narrative currents
├── 03-Eddies/           # Topic clusters
├── 04-Praxis/           # Actionable insights
├── 05-Wavelength/       # Archetypal Wavelength notes
├── 06-Frequencies/      # APTITUDE frequency notes
├── 07-Voice/            # Voice material and drafts
├── 08-Decisions/        # Decision frameworks
├── 09-Reference/        # External references
├── 10-Liminal/          # In-between content
├── 11-Other-Authors/    # Other writers' work, kept apart from your voice
└── AGENTS.md            # Per-vault agent contract
```

## Quickstart

To use Creek, [install a release with one
command](creek-tools/docs/getting-started.md#1-install). From a clone:

```bash
cd creek-tools
uv sync --all-extras                               # or: pip install -e '.[embeddings]'
creek init --vault ~/Obsidian/Creek-Vault          # pick a path OUTSIDE this repo
creek redact --scan --source ~/exports --report
creek process --source ~/exports --vault ~/Obsidian/Creek-Vault
```

`creek init` refuses paths inside a git repository unless you pass
`--allow-in-repo`. Classification needs a reachable model: by default, a local
Ollama server. After upgrading, `creek skills sync` re-deploys the canonical
schema skills into an existing vault.

See [`creek-tools/README.md`](creek-tools/README.md) for installation options,
the command reference, and configuration. Task guides live under
[`creek-tools/docs/`](creek-tools/docs/README.md):

| If you want to… | Read |
| --- | --- |
| Run your first pipeline end to end | [getting-started](creek-tools/docs/getting-started.md) |
| Pick the right ingestor for an export | [ingestion](creek-tools/docs/ingestion.md) |
| Scan and apply redactions before ingesting | [redaction](creek-tools/docs/redaction.md) |
| Configure classification and model providers | [classification](creek-tools/docs/classification.md) |
| Surface resonances, threads, and eddies | [linking](creek-tools/docs/linking.md) |
| Generate reports, mine ideas, draft essays | [generation](creek-tools/docs/generation.md) |
| Author with the Writing Desk | [writing-desk](creek-tools/docs/writing-desk.md) |
| Keep a vault current on a schedule | [sync-workflow](creek-tools/docs/sync-workflow.md) |
| Keep the vault tidy or purge content | [cleaning-and-purge](creek-tools/docs/cleaning-and-purge.md) |
| Edit `creek_config.yaml` | [configuration](creek-tools/docs/configuration.md) |
| Connect an agent over MCP | [mcp](creek-tools/docs/mcp.md) |
| Call the `/v1` HTTP API | [api](creek-tools/docs/api.md) |
| Run the Discord bot | [CrawDad](crawdad/README.md) |

## Hosting

- **One vault on a server** — the root [`Dockerfile`](Dockerfile) packages a
  single `creek-tools-api` process for one vault; see the
  [container runtime guide](creek-tools/docs/container-runtime.md).
- **Vaults for other people** — the provisioning control plane
  ([`Dockerfile.control-plane`](Dockerfile.control-plane)) creates and routes
  per-user managed vaults; see the
  [provisioning guide](creek-tools/docs/provisioning-control-plane.md) and the
  [Fly pilot runbook](creek-tools/docs/managed-vault-fly-pilot.md).

## Tech stack

| Layer | Tools |
| --- | --- |
| Language | Python 3.11.5+ (CI covers 3.11, 3.12, 3.13) |
| CLI | Typer, Rich |
| Data models | Pydantic v2 |
| Agent and HTTP surfaces | MCP Python SDK, Starlette, Uvicorn |
| Embeddings | `sentence-transformers` (local), NumPy, PyArrow cache |
| Model providers | Ollama (default, local); Anthropic, OpenAI, Gemini (opt-in) |
| Document parsing | `python-docx`, `python-pptx`, `openpyxl`, `pdfminer.six`, `pytesseract` |
| Vault output | Markdown with YAML frontmatter (Obsidian-compatible) |
| Packaging | `uv` with a committed `uv.lock` |

## Development

Each subproject has its own quality scripts and standards. Run
`./scripts/check-all.sh` from `creek-tools/` (or `crawdad/`) before every
commit; the thresholds it enforces are documented in
[`creek-tools/CLAUDE.md`](creek-tools/CLAUDE.md) and configured in
[`creek-tools/pyproject.toml`](creek-tools/pyproject.toml). Repository-wide
conventions are in [`CLAUDE.md`](CLAUDE.md).

## Knowledge graph

This repository publishes a [graphify](https://github.com/Graphify-Labs/graphify)
code graph as assets on the rolling
[`knowledge-graph` release](https://github.com/Geoffe-Ga/Creek-Vault/releases/tag/knowledge-graph)
rather than committing it. The
[Knowledge graph workflow](.github/workflows/graph-update.yml) rebuilds it on
a schedule (keyless, AST-only) and adds a semantic layer over
`docs/Ontology/` and `docs/decisions/` when an API key secret is configured.
To query it locally, install the `graphifyy` version pinned in that workflow,
then download the release's `graph.json` or build it yourself:

```bash
graphify extract . --code-only
graphify query "how does the link engine detect eddies"
```

## License

MIT. See [`LICENSE`](LICENSE).
