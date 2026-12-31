# Configuration

`creek-tools` reads its configuration from `<vault>/00-Creek-Meta/creek_config.yaml`. The file is parsed into the Pydantic models defined in [`creek/config.py`](../creek/config.py); env-vars prefixed with `CREEK_` override individual fields. **API keys are never stored in the YAML — they come from the environment** (e.g. `ANTHROPIC_API_KEY`).

This page is the field-by-field reference. Every section maps to a `BaseModel` you can read in `config.py`.

## Adding a config field: consumed, or declared dormant

Every field of `CreekConfig` is shipped into a user's vault by `creek init`, so a field that no production code reads is a knob wired to nothing — and `ruff`, `mypy --strict`, `radon` and `interrogate` all pass on one. `tests/test_config_contract.py` is the gate that does not (issue #1042). It derives the field list from the live Pydantic model and asserts each leaf field is either:

- **read** somewhere under `creek/` or `creek_mcp/` — the test resolves attribute chains through annotations, `load_config`-style helpers, aliases, `self` attributes, structural `Protocol`s, a model's own accessor methods and dynamic `getattr`; or
- **listed in `DORMANT_CONFIG_FIELDS`** with a reason citing the issue that tracks wiring it in.

The allowlist is a ratchet: a field that is both allowlisted *and* read fails as a stale entry, so the list can only shrink. If you add a field and the contract fails, wire it up or declare it — do not delete the assertion. Fields currently on the allowlist are documented below only as *configured*, never as effective.

## The three-pass pipeline

`creek process` runs in three named passes (FEAT-005); **network egress only in Pass 3.**

| Pass | Scope | What it does |
|------|-------|--------------|
| **Pass 1 — deterministic, local** | No network | Ingestion, redaction, the privacy tier, frontmatter generation. |
| **Pass 2 — local model-based** | No network | Embeddings (sentence-transformers), OCR (pytesseract), future Whisper transcription. Local model inference only. |
| **Pass 3 — the configured model** | Local or network | Classification of every fragment by the model its privacy tier routes to (INTIMATE stays local), LLM-driven compile, lint semantic checks. |

Classification is the model's or nothing ([#2157](https://github.com/Geoffe-Ga/Creek-Vault/issues/2157)). The keyword pass that used to classify in Pass 1, and `creek process --no-llm`, which kept it as the only pass, are deleted. With no reachable model `creek process` writes its fragments tiered and unclassified, stops before linking, and exits `1`.

After every run a one-line summary is appended to `<vault>/00-Creek-Meta/Processing-Log/run-summary.jsonl` and printed to stdout, e.g.

```
Model: 7431 classified | Local-model: 9323 embedded/OCR'd | Unclassified: 12 (no model verdict)
```

The summary is consumed by the audit report (FEAT-006).

## Top-level

```yaml
vault_path: ~/Obsidian/Creek-Vault
source_drive: ~/exports
```

| Field          | Default         | Notes |
|----------------|-----------------|-------|
| `vault_path`   | `.`             | Absolute path to the Obsidian vault. |
| `source_drive` | `.`             | Default `--source` for `creek process` / `creek ingest`. |

**`timezone` was removed in #1339.** It had zero production readers, and a
configurable anchor would have been actively harmful: `generate_fragment_id`
(`creek/ingest/base.py`) hashes `timestamp.isoformat()`, whose rendered UTC
offset changes with the zone, so a settable `timezone` would mint a
different `frag-…` id for the same instant depending on operator config —
reopening the id-derivation bug #1329 already required a vault migration
(`creek/ingest/pin_ids.py`) to fix. Creek anchors every timestamp it writes
to **America/Los_Angeles** by ontology mandate §8.3 (`creek/time.py`,
`LA_TZ`) — a design invariant, not a per-operator preference. If your
`creek_config.yaml` still has a `timezone:` line, the file still loads, but
you'll see a `WARNING` on load: the key is ignored and safe to delete.

## `llm` — language model provider

```yaml
llm:
  provider: ollama
  model: mistral          # optional; omit to use the provider's own default
  ollama_url: http://localhost:11434
  batch_size: 50
  max_concurrent: 1       # optional; see below
```

| Field            | Default   | Notes |
|------------------|-----------|-------|
| `provider`       | `ollama`  | `ollama` or `anthropic`. |
| `model`          | *(unset)* | Model id understood by the provider; when omitted each provider uses its own default (`mistral` for Ollama). An explicit value is always sent verbatim. |
| `ollama_url`     | `http://localhost:11434` | Base URL when `provider: ollama`. |
| `request_timeout_seconds` | 600 | How long to wait for one answer from Ollama. A computer without a graphics chip can take minutes over one note; raise it for a slower computer or a larger model. A managed vault waits 30. |
| `context_tokens` | *(unset)* | How much Ollama is asked to read at once, in tokens. Unset, Creek asks for what each prompt needs, from 8,192 to 32,768. A lower number uses less memory, and Ollama then cuts long prompts from the start. |
| `batch_size`     | `50`      | Items per batch call. |
| `max_concurrent` | *(unset)* | Requests in flight at once. Unset, Creek sends Ollama one at a time and any other provider five. Ollama answers one at a time unless you start it with `OLLAMA_NUM_PARALLEL`, and a note waiting its turn uses up its own `request_timeout_seconds`. |

When `provider: anthropic`, set `ANTHROPIC_API_KEY` in the environment. Local Ollama models require nothing in the environment beyond the server being running.

Some of Ollama's models run on its own servers. Their names end in `cloud`, as `gpt-oss:120b-cloud` does, and the Ollama on your computer forwards the text. Creek treats such a model as a cloud one, under the provider name `ollama-cloud`, which you needn't write yourself. It never gets an `intimate` note, and it needs `CREEK_CLOUD_CONSENT=1` ([#2667](https://github.com/Geoffe-Ga/Creek-Vault/issues/2667)).

The flat block above is the `default` stage. The `llm` block also accepts **per-stage routing** — a `default` plus optional `classification` / `generation` / `frontend` overrides and a `writing_desk` role map — so classification can run locally while generation uses a cloud model, with `Intimate`-tier fragments guaranteed never to reach a cloud provider. The flat block keeps working unchanged. See [Per-stage model routing](../README.md#per-stage-model-routing) for the full shape, the privacy guarantee, and migration notes.

## `embeddings` — semantic similarity

```yaml
embeddings:
  model: all-MiniLM-L6-v2
  similarity_threshold: 0.75
  cache_dir: null
  batch_size: 32
```

| Field                  | Default              | Notes |
|------------------------|----------------------|-------|
| `model`                | `all-MiniLM-L6-v2`   | Sentence-transformer model. |
| `similarity_threshold` | `0.75`               | Cosine cutoff for a resonance edge. |
| `cache_dir`            | `null`               | Override for the HuggingFace cache. |
| `batch_size`           | `32`                 | Texts per encode batch. |

## `ocr` — image / PDF OCR

```yaml
ocr:
  enabled: true
  engine: pytesseract
  languages: [eng]
  min_confidence: 0.6
```

**Every field in this block is live** as of #1517. All four reached
`creek ingest --type image` and `creek process` in that change, and all
four left `DORMANT_CONFIG_FIELDS` in `tests/test_config_contract.py`.
That allowlist is a ratchet: it fails the moment a *listed* field is
read, and a separate assertion fails the moment an *unlisted* field is
not — so their absence from it is machine-checked proof that production
consults them, re-derived on every test run rather than asserted here.

A file an assistant sends obeys the same block: `creek.upload`, `creek.ingest`
and `POST /v1/uploads` read it from the vault they serve. Before #2406 they
passed none, so a scanned PDF was stored as an empty note and a picture was read
even under `enabled: false`.

(`creek sync` never routes to either ingestor — no entry in
`sync.sources` maps to the image ingestor and `SourcePaths` has no image
field, and `_SYNC_INGEST_TYPE` has no `document` entry.)

Note the registry key is **`image`**, singular: `creek ingest --type
images` is not a valid invocation.

Scanned PDFs **are** covered by this block as of #1639, on
`creek ingest --type document` and `creek process` — the same two commands
as the rest of the table, and no others. `DocumentIngestor` detects an
image-only PDF and routes it to `ImageIngestor.ingest_pdf`, which honours
`engine`, `languages` and `min_confidence` exactly as it does for a
standalone image. Note the command: the route lives on `--type document`,
not `--type image`, because `.pdf` is not in `IMAGE_EXTENSIONS` and the
image ingestor never discovers one.

`enabled: false` behaves differently on the two paths, and the difference
is intentional. For images it declines the **whole pass** — OCR is all
that pass does. For documents it declines only the scanned-PDF leg: DOCX,
TXT, HTML and RTF ingest normally and the console names the config key,
the file count and what to change. Stopping every document ingest because
OCR was switched off would be a blast radius a boolean should not have.

**Migration note.** A scanned PDF ingested *before* #1639 wrote one
fragment keyed `<source_key>`; after it, the same file writes N fragments
keyed `<source_key>#page-1…N`. The old key matches nothing, so the
original fragment is neither updated nor tombed — `document` is
deliberately absent from `TOMBING_SOURCES`, and an ingest run does not get
to delete vault content on a heuristic. The stranded artifact is the
empty-bodied fragment the old path produced. Delete it yourself once you
are satisfied the new per-page fragments are right.

| Field            | Default        | Effect |
|------------------|----------------|-------|
| `enabled`        | `true`         | Master switch for the OCR pass. `false` means no OCR engine is created — so a vault with OCR off needs no `tesseract` binary, and an invalid `engine` name is never resolved. For `--type image` the whole pass is skipped; for `--type document` only the scanned-PDF leg is skipped and every other document still ingests. Either way the run says so on the console rather than silently writing nothing. No other source type is affected. |
| `engine`         | `pytesseract`  | Selects a backend from `creek.ingest.images.OCR_ENGINES`. An unknown name **refuses the run** (exit 2) and lists the known names; it never falls back to the default. `pytesseract` is the only backend shipped — register another in `OCR_ENGINES` to add one. |
| `languages`      | `[eng]`        | Tesseract language codes, in priority order. Joined with `+` into Tesseract's `lang` argument, so `[eng, fra]` becomes `eng+fra`. Blank entries are dropped; a list with no usable code refuses the run. |
| `min_confidence` | `0.6`          | Range `[0.0, 1.0]`. An image, or a scanned-PDF page, whose OCR confidence falls below it is tagged `review: pending_review` in the fragment's frontmatter. #1517 also made that marker reach disk — before it, `Fragment`'s `extra="ignore"` dropped the key during the write, so the threshold decided nothing observable. No command filters on the resulting key; it is a marker for a human reader. |

## `linking` — resonance / thread / eddy thresholds

```yaml
linking:
  # Minimum sizes
  thread_min_fragments: 3
  eddy_min_fragments: 5

  # Eddy (DBSCAN) detector thresholds
  eddy_eps: 0.3
  eddy_min_samples: 5
  eddy_correlation_threshold: 0.3

  # Thread detector thresholds
  thread_window_days: 30
  thread_similarity_threshold: 0.6

  # Cluster-size guardrail
  cluster_size_ceiling: 500
  cluster_max_fraction: 0.10
  cluster_split_max_depth: 3
  eddy_split_eps_step: 0.05
  thread_split_similarity_step: 0.1

  # Message-stream segmentation
  stream_platforms: [discord, email]
  stream_episode_max_gap_hours: 24
  stream_episode_max_span_days: 30
```

`temporal_window_hours` and `thread_union_without_embeddings` were deleted in [#2159](https://github.com/Geoffe-Ga/Creek-Vault/issues/2159) with the temporal linker and the frequency-only thread mode. A config that still carries either loads unchanged; the keys do nothing.

### Windows and minimum sizes

| Field                  | Default | Notes |
|------------------------|---------|-------|
| `thread_min_fragments` | `3`     | Minimum chain length for a thread. |
| `eddy_min_fragments`   | `5`     | Minimum cluster size for an eddy. |

### Detector thresholds

Previously hard-coded module constants, exposed by [ADR-0008](architecture/ADR/0008-bounding-cluster-degeneration-in-message-streams.md). Every default equals the constant it replaced, so a vault whose `creek_config.yaml` predates these keys clusters identically after the upgrade.

| Field                             | Default | Notes |
|-----------------------------------|---------|-------|
| `eddy_eps`                        | `0.3`   | Maximum cosine **distance** for a DBSCAN neighbour — `0.3` means an edge at cosine similarity ≥ `0.70`. Range `(0.0, 1.0)`. Lowering it tightens every cluster but cannot, on its own, separate a continuous message stream (that is what `stream_platforms` is for). |
| `eddy_min_samples`                | `5`     | Minimum neighbourhood size for a DBSCAN core point. Minimum `1`. |
| `eddy_correlation_threshold`      | `0.3`   | Absolute Spearman ceiling above which a candidate cluster is judged *thread-like* (content drift correlates with chronological rank) and filtered out of the eddy set. Range `[0.0, 1.0]`. |
| `thread_window_days`              | `30`    | Sliding-window width, in days, for **thread detection**. Minimum `1`. |
| `thread_similarity_threshold`     | `0.6`   | Cosine similarity a pair must *strictly exceed* to join one thread. Range `[0.0, 1.0]`. |

### Cluster-size guardrail

The last line of defence against a single eddy or thread swallowing the vault. It is a guardrail, not the cure — see ADR-0008.

| Field                          | Default | Notes |
|--------------------------------|---------|-------|
| `cluster_size_ceiling`         | `500`   | Absolute member count below which a cluster is never split. The effective ceiling is `max(cluster_size_ceiling, floor(corpus_size × cluster_max_fraction))`, so the absolute floor dominates ordinary vaults and the guardrail stays inert until a corpus is large enough for degeneration to matter. Minimum `1`. |
| `cluster_max_fraction`         | `0.10`  | Largest share of the corpus a single eddy or thread may hold. Range `(0.0, 1.0]`; **`1.0` is the documented opt-out** — one cluster may then span everything. |
| `cluster_split_max_depth`      | `3`     | Re-clustering rounds allowed per oversized cluster. `0` disables splitting entirely, sending any oversized cluster straight to noise. Minimum `0`. |
| `eddy_split_eps_step`          | `0.05`  | Amount `eddy_eps` is tightened by on each re-clustering round. Range `(0.0, 1.0)`. |
| `thread_split_similarity_step` | `0.1`   | Amount `thread_similarity_threshold` is raised on each re-clustering round. Range `(0.0, 1.0)`. |

A cluster still over the ceiling once **both** bounds are exhausted — the depth budget, and the tightening schedule leaving its valid range (epsilon may never reach `0.0`, similarity may never reach `1.0`) — is **discarded to noise**: its members carry no `eddies:` / `threads:` link at all. Each discard logs a `WARNING` naming the clustering domain and the size, and `creek link` reports the total as `N fragment(s) discarded as unsplittable`.

### Message-stream segmentation

A continuous chat stream violates the precondition both detectors rely on — clusters separated by low-density regions — so no threshold value can separate it. Stream fragments are instead partitioned into independent clustering domains (conversation episodes) *before* any similarity graph is built.

| Field                          | Default              | Notes |
|--------------------------------|----------------------|-------|
| `stream_platforms`             | `[discord, email]`   | Source platforms whose fragments are cut into conversation episodes, keyed on `(platform, series, episode_index)` where `series` is the channel, else the conversation id, else the interlocutor. The default names the two platforms Creek already routes to `01-Fragments/Messages/`; chat *transcripts* (`claude`, `chatgpt`) stay long-form material in the shared domain. An **empty list disables segmentation**. Every value must name a `creek.models.SourcePlatform` member — a typo is rejected at load rather than silently disabling segmentation. |
| `stream_episode_max_gap_hours` | `24`                 | Inactivity gap, in hours, that ends a conversation episode — the primary, conversational rule. Inclusive: a gap exactly this long does not cut. Minimum `1`. |
| `stream_episode_max_span_days` | `30`                 | Maximum span, in days, of a single episode — the backstop for a channel that never falls idle, so a permanently-busy channel yields channel-month units rather than one multi-year blob. Inclusive. Minimum `1`. |

Every fragment that is not from a `stream_platforms` platform lands in one shared domain, so cross-source resonance, cross-platform eddies and multi-year threads over long-form material behave exactly as before.

## `classification` — review routing

`confidence_threshold` and `reatomize_threshold` were the keyword classifier's floor and were deleted with it in [#2157](https://github.com/Geoffe-Ga/Creek-Vault/issues/2157); a config that still carries them loads unchanged and they do nothing.

```yaml
classification:
  auto_classify_sources: [claude, chatgpt, discord]
  human_review_sources: [journal]
  join_short_chats: true   # false: sort every chat message by itself
  reatomize: false   # true: cut a note where its phase changes (see classification.md)
```

| Field                   | Default                          | Notes |
|-------------------------|----------------------------------|-------|
| `auto_classify_sources` | `[claude, chatgpt, discord]`     | Sources whose fragments pass through without review. |
| `human_review_sources`  | `[journal]`                      | Sources whose fragments **always** require review. |
| `join_short_chats`      | `true`                           | Short messages of one conversation are [joined into one note](classification.md#short-chat-messages-are-joined-first) before they are sorted. `false` sorts each by itself. Notes that were joined already stay joined. |

## `context` — non-user content

```yaml
context:
  mode: context_metadata
  quality_penalty: 0.5
```

| Field             | Default              | Notes |
|-------------------|----------------------|-------|
| `mode`            | `context_metadata`   | `context_metadata` (others' content is metadata only), `low_priority` (separate fragments, reduced quality), or `skip` (drop entirely). |
| `quality_penalty` | `0.5`                | Multiplier applied to the quality score in `low_priority` mode. |

## `redaction`

```yaml
redaction:
  enabled: true
  dry_run: false
  custom_patterns:
    employer_id: "EMP-\\d{6}"
  false_positive_allowlist:
    - "test@example.com"
  supported_extensions:
    - .md
    - .txt
    - .json
  exclude_patterns:
    - .git/
    - node_modules/
  min_confidence: 0.6
  replacement_template: "[REDACTED:{name}]"
```

| Field                       | Default                | Notes |
|-----------------------------|------------------------|-------|
| `enabled`                   | `true`                 | Master switch. |
| `dry_run`                   | `false`                | When `true`, `--apply` plans but doesn't write. |
| `custom_patterns`           | `{}`                   | Extra regex name → pattern map merged with built-ins. |
| `false_positive_allowlist`  | `[]`                   | Exact strings to leave alone. An entry must equal the whole match or the whole token around it. Never list a token that holds a real secret: part of it would stay readable. See [redaction.md](./redaction.md#before-you-add-to-false_positive_allowlist). |
| `supported_extensions`      | (text)                 | File extensions the scanner walks. |
| `exclude_patterns`          | (vcs)                  | Path globs to skip. |
| `min_confidence`            | `0.6`                  | Threshold for the generic high-entropy detector; range `[0.0, 1.0]`. Higher demands more entropy before flagging. |
| `replacement_template`      | `"[REDACTED:{name}]"`  | Marker template for `--apply`. Must contain the `{name}` placeholder; other placeholders are rejected at config-load time. |

## `google_drive`

```yaml
google_drive:
  credentials_file: credentials.json
  token_file: token.json
  scopes:
    - https://www.googleapis.com/auth/drive.readonly
  staging_dir: google-drive-export/
```

| Field              | Default                            | Notes |
|--------------------|------------------------------------|-------|
| `credentials_file` | `credentials.json`                 | OAuth client credentials JSON downloaded from Google Cloud. |
| `token_file`       | `token.json`                       | Refresh token cache. Created with mode `0o600`. |
| `scopes`           | `[drive.readonly]`                 | OAuth scopes; **read-only by default and recommended**. |
| `staging_dir`      | `google-drive-export/`             | Where mirrored files land. |

### Security considerations

The `token_file` stores a long-lived OAuth **refresh token** in
plaintext. It is written at mode `0o600`, which keeps other Unix users
out, but anything running as the same user — malware, an Obsidian
plugin, an unencrypted backup, or a clipboard manager that snapshots
the file — can lift the token. The token grants `drive.readonly`
access until you revoke it.

Recommended hygiene:

- **Encrypt the disk.** Enable FileVault (macOS) or LUKS (Linux) so an
  offline attacker cannot read the token from a stolen device. This is
  the single most important mitigation; the rest of this section
  assumes the disk is already encrypted at rest.
- **Treat `token.json` as a secret.** Add it to `.gitignore` and to
  any backup-tool exclusion list.
- **Rotate or revoke after exposure.** If the file is ever copied off
  the host (shared screenshot, accidental commit, third-party sync),
  run `creek gdrive --revoke` to invalidate it both locally and at
  Google. The command best-effort posts to
  <https://oauth2.googleapis.com/revoke>, then overwrites the local
  file with zeros and unlinks it. You can also revoke manually from
  <https://myaccount.google.com/permissions>.
- **Re-authorise sparingly.** Each `--download` run reuses the cached
  token; you only need to re-authorise after a `--revoke` or after the
  token expires.

For the broader picture of what is and isn't protected, see
[`security/threat-model.md`](security/threat-model.md).

## `cleaning` — per-source filters

```yaml
cleaning:
  discord:
    skip_bots: true
    skip_emoji_only: true       # drops emoji-ONLY messages
    skip_commands: true
    skip_media_only: true
    skip_below_min_length: true
    flag_link_dumps: true
    min_length: 3
    command_prefixes: ["/", "!", "."]
    strip_emoji: false          # edits a kept message; not yet implemented (#1041)
  chatbot:
    min_human_turn_length: 20
    code_block_threshold: 0.9
    max_abandoned_turns: 2
    skip_system_prompts: true
    skip_tool_outputs: true
    collapse_regenerations: true
  markdown:
    skip_empty_files: true
    min_body_length: 10
  google_drive:
    deduplicate: true
    filter_empty_docs: true
    multi_author_threshold: 0.5
  validation:
    min_content_length: 20
    require_metadata: true
  deduplication:
    strategy: fuzzy             # exact | fuzzy
    similarity_threshold: 0.85
  hygiene:
    track_orphans: true
    orphan_age_days: 30
    stale_review_days: 14
```

The cleaning sub-tree describes the source-specific filters. **Nothing reads it
yet** — wiring it into `creek ingest` is tracked by
[#1041](https://github.com/Geoffe-Ga/creek-tools/issues/1041); until then the
filters run on the defaults shown above, which are the values written here.

The values *are* the live ones. Before
[#1519](https://github.com/Geoffe-Ga/creek-tools/issues/1519) this sample was a
second, drifted copy: it advertised `min_message_length: 10` where the Discord
filter ran on 3, `accept_threshold: 0.7` where the quality scorer used 0.6, and
`staleness_days: 90` for two scanners running at 30 and 14. The block above is
now generated from the model itself, so it cannot drift again without the tests
noticing.

If you have a `creek_config.yaml` written before #1519, it still loads: Creek
migrates the old key names on the way in and logs a warning naming the
replacement. Where the old key merely carried the old *default*, Creek adopts
the corrected default rather than preserving a value nobody chose — so, for
example, a `min_message_length: 10` you never edited becomes `min_length: 3`
rather than silently arming a stricter Discord filter. A value you did change is
carried across unchanged.

A `quality:` block (and the `validation.min_words` /
`validation.max_stop_word_ratio` keys #1519 relocated into it) is now ignored:
the rule-based quality scorer it configured was retired by
[#2162](https://github.com/Geoffe-Ga/Creek-Vault/issues/2162). An old file that
still carries it loads unchanged; you can delete the block.

## `sources` — default input directories

```yaml
sources:
  claude: chatbot-exports/claude/
  chatgpt: chatbot-exports/chatgpt/
  discord: discord-export/
  gdrive: google-drive-export/
  aptitude: projects/aptitude/course-files/
  essays: writing/substack/
  journal: personal/journal/
  code: projects/
```

These are **relative to `source_drive`**. `creek process` walks them in order. Override on the CLI with `--input` for one-off runs.

### `sources.encoding` — when you know how a CSV file was written

Creek detects a CSV file's encoding. It cannot tell Czech, Turkish and other
Latin-script files in an older encoding from a Western one, so it reads them
as `cp1252`, garbles some letters and logs a warning. If you know the
encoding, name it for the folder or file:

```yaml
sources:
  encoding:
    exports/czech/: iso8859-2
    exports/turkish/people.csv: cp1254
```

- **Every CSV file under the folder is read that way**, with no detection. The
  closest entry wins, so a file or a subfolder can have its own. A UTF-8 file
  in a folder set to `iso8859-2` comes out garbled, so keep such files apart.
- **A relative entry starts at `source_drive`.** An absolute path or `~` also
  works, for a folder you pass to `--input`.
- **The name is any [encoding Python knows](https://docs.python.org/3/library/codecs.html#standard-encodings).**
  A name it does not know stops the config from loading.
- **A file that does not decode is reported as an error and skipped.** Creek
  does not try another encoding.
- **Only CSV files are affected.** Other text files are still detected, and an
  `.xlsx` file carries its own encoding.
- **A note you already imported keeps its text.** Delete the garbled note, then
  import the file again.

It applies to `creek ingest`, `creek process` and the Google Drive sync. The
MCP tools `creek.ingest` and `creek.upload`, and `POST /v1/uploads`, still
detect the encoding.

## Seeding: what is and is not configurable

Getting source material into a vault is documented end to end in
[seeding.md](./seeding.md). This section is the config-side companion, and it
is deliberately short: **the seeding epic ([#1523](https://github.com/Geoffe-Ga/Creek-Vault/issues/1523))
added no new `creek_config.yaml` fields.** What it added is a network surface
whose controls are environment variables and request headers. Listing knobs
that do nothing is the failure mode this repository tracks as
[#1041](https://github.com/Geoffe-Ga/Creek-Vault/issues/1041), so nothing
below is listed unless it was observed changing behaviour.

### Controls that work

| Control | Kind | Observed effect |
|---------|------|-----------------|
| `CREEK_MCP_CONSUMER_TOKENS` | Environment variable | **Required.** With it unset, `create_app()` raises `ValueError: CREEK_MCP_CONSUMER_TOKENS is not set (consumer=token pairs). /v1 has no anonymous access, so it refuses to serve without authentication configured.` A token under 32 characters is refused at startup too, naming the length and the rotation recipe. An unauthenticated request gets `401 unauthenticated`. Format and rotation: [api.md](./api.md). |
| `X-Creek-Tier-Ceiling` | Request header | Sets the tier ceiling for one `/v1` request; absent, it is `open`. A `tier: personal` upload at the default ceiling is refused `403 privacy_refused`; the identical upload with `X-Creek-Tier-Ceiling: personal` returns `200` and the fragment lands `privacy_tier: personal`. `intimate` is not an accepted value — `GET /v1/capabilities` advertises `ceilings: ["open", "personal"]` with `intimate_never_egresses: true`. |
| `tier` (per upload) | Request field | Required on every `POST /v1/uploads` and every `creek.upload` call, never defaulted, and checked **before any byte is decoded**. |
| [`google_drive`](#google_drive) | YAML block | The Drive connector's credential, token, scope and staging paths. Unchanged by this epic. Pass `creek gdrive --vault <path>` to use that vault's values. Without `--vault` or `CREEK_CONFIG` it reads `creek_config.yaml` from the working directory, and with none there it runs on built-in defaults and prints `Config file creek_config.yaml not found; running with built-in defaults.` |
| [`sources`](#sources--default-input-directories) | YAML block | Default input directories for `creek process`, relative to `source_drive`. |

### Deliberately not configurable

These come up as "where do I set this?" and the answer is that you cannot —
stated here so nobody goes looking for a field that does not exist.

| Not configurable | Where it is fixed | Why it matters |
|------------------|-------------------|----------------|
| The **10 MiB** upload cap | `MAX_UPLOAD_BYTES` in `creek_mcp/tools/upload.py` | Checked on the encoded length, then the decoded length, before anything is written. |
| The **tier a CLI-seeded fragment gets** | `DEFAULT_TIER` in `creek/vault/tier_reading.py`; no config key changes it | A fragment is `privacy_tier: personal` unless its own front matter or `creek ingest --tier` says otherwise. See [seeding.md § Privacy of seeded content](./seeding.md#privacy-of-seeded-content). |
| **Which ingestor an uploaded extension routes to** | `_EXTENSION_ROUTES` in `creek/ingest/gdrive.py`, pinned by `tests/test_seeding_docs_capability_set.py` | There is deliberately no `source_type` override on the upload surface. |
| Whether an export **archive** is unpacked | `ARCHIVE_SUFFIXES` in `creek/ingest/archive.py` — `.zip` only | `.tar` and friends are refused. **The refusal text differs by surface**: the `creek.upload` MCP tool names the remedy — *"Creek unpacks .zip export archives, so re-pack this one as .zip and send that"* — while the identical bytes to `POST /v1/uploads` come back as a `415` carrying the generic `unsupported_source` message, the same one a `.json` gets, with no repack remedy. Both executed. |

## `voice_audience_weighting` — graduated voice authority

```yaml
voice_audience_weighting:
  enabled: true
  privacy_tier_authority:
    open: 1.5          # public-facing work carries the most authority
    personal: 1.0      # baseline
    unclassified: 0.75
    intimate: 0.0      # also excluded from the corpus entirely, upstream
  representativeness_authority:
    self: 1.0
    endorsed: 0.9
    aspirational: 0.6
    reference: 0.3     # borrowed material keeps near-zero influence
  platform_authority:
    essay: 2.0          # audience-facing platforms outrank private ones
    substack: 2.0
    journal: 0.1
    messages: 0.4
    discord: 0.4
    chatgpt: 0.3
    claude: 0.3
  audience_authority:
    audience-facing: 2.0   # the model's #634 audience verdict (#2158)
    private: 0.1
    mixed: 1.0              # neutral; a fragment no model has judged also weighs 1.0
```

`platform_authority` and `audience_authority` are seeded into every vault by `creek init` alongside the two maps above, but **not every report reads all four** — this is the part of the section that trips people up:

| Path | Formula | Reads |
|------|---------|-------|
| **Citation density** of a voice profile — `creek report --type voice`, the MCP `voice` report and the `/v1` voice job | `privacy_tier_authority[tier] × representativeness_authority[value]` | Only these two maps. `platform_authority` and `audience_authority` have no effect here. |
| **Fingerprint** — `creek report --type fingerprint` | `audience_authority[audience] × privacy_tier_authority[tier] × representativeness_authority[value] × platform_authority[platform]` | All four maps. |

**The weighting no longer ranks exemplars (#2161).** Which passages a register keeps as samples, and which bodies a profile quotes under `### Sample Passages`, are a model's judgment now: the model is shown each candidate's audience and asked to prefer work written for one when two are equally strong, but no multiplier decides it. On the voice-profile path the weighting only shapes the measured `citation_density` — the rate at which the profile's voice prompt tells drafts to quote their sources — as a weighted mean over the register's whole corpus, so public-work citation habits dominate. Setting `enabled: false` makes every authority `1.0` (an unweighted mean). A key you leave out keeps its default (see [weight maps](#weight-maps-set-one-entry-keep-the-rest)), and a value with no default at all counts as `1.0`, so a new privacy tier, representativeness value, platform, or audience classification never silently zeroes a fragment out.

**A `0.0` authority means two different things depending on the path.** On the fingerprint path it is a membership gate: `_eligible_texts` drops a fragment from the corpus outright when its combined weight is not greater than zero, so `intimate: 0.0` (the default) keeps intimate fragments out of the fingerprint. Note when that actually bites: `_eligible_texts` already skips intimate fragments outright unless its caller passes `include_intimate=True`, so on a default run the zero authority is a redundant second gate. It becomes the operative one precisely when an operator opts intimate content in — at which point the shipped `0.0` quietly overrides that opt-in. If you deliberately want intimate writing in your fingerprint, you must raise `privacy_tier_authority.intimate` above zero as well. On the voice-profile path a `0.0` only removes a fragment's citation habits from the mean. **Do not set any authority to zero expecting it to exclude fragments from the exemplar corpus, register samples, or lexicon — it will not.** Exclusion there is the job of the privacy-tier ceiling and the self-authorship/consent gates, described next.

**This is not a privacy control.** Setting `enabled: false`, or editing any of the four maps, never widens who is eligible for the voice corpus. Membership is decided upstream and independently of this section — by the privacy-tier ceiling (`--include-tier`, #968) and the self-authorship/consent gates in `VoiceExemplarCollector._eligible_register` — before any passage reaches the model or any authority multiplier is applied. No value of `voice_audience_weighting`, not even `intimate: 10.0`, can admit an intimate or above-ceiling fragment into the corpus.

**Upgrade note.** The values `creek init` writes above are byte-identical to the code defaults the voice path was already using before this section was wired to the vault's file (issue #1313).

## Weight maps: set one entry, keep the rest

Seven settings are tables of weights: `category_weights`, `feature_weights` and
`authorship_weights` under `ai_style`, and the four `*_authority` maps under
`voice_audience_weighting`. What you write in one is laid over its defaults, so
this raises one category and leaves the other four alone:

```yaml
ai_style:
  category_weights:
    lexical: 1.5
```

Until [#1949](https://github.com/Geoffe-Ga/Creek-Vault/issues/1949) a map you set
replaced the whole table. A vault that set one entry lost every other default,
including any a later release added. A config written by `creek init` lists
every entry, so it loads to the same weights as before. If yours sets only part
of a map, the entries you left out now use the defaults.

To use exactly the entries you list and none of the defaults, say so inside the
map:

```yaml
ai_style:
  authorship_weights:
    replace: true
    journal: 1.0
```

The range rules (finite, not negative, zero allowed) apply to the merged map. To
see the weights a vault really runs with:

```console
python -m creek.effective_weights --vault <path>
```

Two other tables are not merged. `sync.sources` turns a source on or off, and
merging it would start pulling a source you had left out. `redaction.custom_patterns`
has no defaults of its own to lose.

## `ai_style` — voice fidelity

```yaml
ai_style:
  enabled: true
  voice_distance_upper: 0.35   # reported as off-voice above this; never a gate
  min_fingerprint_fragments: 5 # below this the fingerprint is "thin"
```

`voice_distance` is the union of the per-tell-family divergences that clear their own margins, so one family diverging by more than about one occurrence per 371 words clears the default `voice_distance_upper` of 0.35, and prose in your own measured voice scores exactly `0.0000`. The score measures slop only: under-using one of your *signature* moves (a feature you use far more than the generic baseline, such as standalone one-line paragraphs in a journal) is listed separately as a **signature gap** — in `creek voice-check`'s output — but never scored (#1945). An essay is not a stack of journal entries, and before #1945 that one gap made a real journaler's own register samples score a median 0.91. The fingerprint also pools every rate by words, so many short notes cannot outvote a few long documents, and markdown headings are not counted as one-line paragraphs. A fingerprint built before #1945 is ignored until `creek report --type fingerprint` rebuilds it. (Before #1936 it was a weighted mean over every family, including the ones that matched you, so a draft needed roughly nine simultaneously tripped families to clear the same ceiling and the check effectively never fired.)

The tells behind `voice_distance` are **report-only measurements** (#2162): `voice_distance_upper` decides what is *reported* as off-voice, and nothing is rewritten, rejected or blocked because of it. `voice_distance_target` and `max_revision_passes` configured the rewrite loop the tells used to drive; the loop is gone, and a file that still sets either key loads unchanged and ignores it. The guard always stamps a `voice_guard_status` on the draft (`measured` or `skipped:*`). See [generation](./generation.md#the-ai-style-tells-are-report-only-measurements-2162).

## `author` — the Writing Desk

```yaml
author:
  max_author_rounds: 3
  graph_breadth_bound: 25
  graph_depth_bound: 2
  retrieval_top_k: 5
  max_reproduced_tier: open
  voice_model: null           # falls back to llm.model
  synthesis_model: null       # reserved; not yet read (#474)
  reflection_model: null      # reserved; not yet read (#474)
```

| Field                 | Default   | Notes |
|------------------------|-----------|-------|
| `max_author_rounds`    | `3`       | Max Conductor voice/reflect rounds before escalation. Bounded `[1, 10]`. |
| `graph_breadth_bound`  | `25`      | Max fragments the Graph specialist's backlink walk expands at each depth level. Minimum `1`. |
| `graph_depth_bound`    | `2`       | Max backlink hops the Graph specialist walks from its seed (`0` = seed only). Minimum `0`. |
| `retrieval_top_k`      | `5`       | How many top-ranked fragments the Retrieval specialist surfaces as evidence. Minimum `1`. |
| `max_reproduced_tier`  | `"open"`  | Highest privacy tier a finished draft may reproduce **verbatim**. One of `open` \| `personal` \| `intimate` \| `unclassified`; `open` is the *strictest* value, not the loosest. The HARD `privacy_compliance` gate enforces the more restrictive of this key and the medium contract's `default_privacy_tier` — a contract can only narrow the gate, never widen it. An unrecognised or null value fails closed to `open`. Full discussion, including the trust-boundary and drift-detection caveats: [writing-desk.md § The reproduction ceiling](./writing-desk.md#the-reproduction-ceiling). |
| `voice_model`          | `null`    | Per-agent model override for the voice call. `null` (default) falls back to `llm.model`. |
| `synthesis_model`      | `null`    | Reserved override for the synthesis step. Synthesis is deterministic today (no LLM call), so this is documented but **dormant**: falls back to `llm.model` and nothing reads it yet. |
| `reflection_model`     | `null`    | Reserved override for the reflection step. Reflection is a deterministic judge today, so like `synthesis_model` this is documented but **dormant**. |

## Environment variables

Every leaf field can be overridden by a `CREEK_…` env-var. Nested keys use double underscores:

```bash
export CREEK_LLM__PROVIDER=anthropic
export CREEK_LLM__MODEL=claude-haiku-4-5-20251001
export CREEK_EMBEDDINGS__SIMILARITY_THRESHOLD=0.78
export ANTHROPIC_API_KEY=sk-ant-...
```

Env-vars take precedence over the YAML file. This is how CI runs `creek-tools` against synthetic configs without touching repo files.

## Where things live

| Concern                        | Path |
|--------------------------------|------|
| YAML config                    | `<vault>/00-Creek-Meta/creek_config.yaml` |
| OAuth refresh token            | `<google_drive.token_file>` (default `token.json`, mode `0o600`) |
| Embedding cache                | `<vault>/00-Creek-Meta/embeddings.parquet` |
| Audit log (purges)             | `<vault>/00-Creek-Meta/audit/purge.jsonl` (hash-chained JSONL) |
| Audit log (redactions)         | `<vault>/00-Creek-Meta/audit/redact.jsonl` (hash-chained JSONL) |
| Audit log (privacy overrides)  | `<vault>/00-Creek-Meta/audit/privacy.jsonl` (hash-chained JSONL) |
| Provenance log (ingest)        | `<vault>/00-Creek-Meta/Processing-Log/provenance.jsonl` (operational; not compliance-grade) |
| Review queue                   | Frontmatter on each fragment (`review: pending`) |
| Skill tree                     | `<vault>/creek-skills/` (override with `creek skills --output`) |
