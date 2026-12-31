# Classification

Classification tags every fragment along five dimensions: **frequency** (the APTITUDE F1–F10 system), **archetypal phase** (Rising, Peaking, Withdrawal, Diminishing, Bottoming Out, Restoration), **mode** (Inhabit, Express, Collaborate, Integrate, Absorb), **register**, and **privacy tier**. The classifier writes its decisions into the fragment's frontmatter; downstream stages (linking, generation) consume those tags.

> Routing fragments through the Anthropic provider sends content to a third party. The privacy-tier system gates this — `intimate` fragments stay local — but the broader trade-offs and the hardening done against prompt-injection (SEC-004) are documented in the [threat model](security/threat-model.md).

## The model, or nothing

Classification is the model's verdict or no verdict at all ([#2157](https://github.com/Geoffe-Ga/Creek-Vault/issues/2157), epic [#2155](https://github.com/Geoffe-Ga/Creek-Vault/issues/2155): "I'd rather fail than pass on keywords and rules"). `creek classify --method llm` is the only method and the default; the keyword `rules` method, its confidence score and `classification.confidence_threshold` were deleted. `--method rules` is refused with the reason.

| Method | Backend                        | Notes |
|--------|--------------------------------|-------|
| `llm`  | Ollama (default) or a cloud provider | Every eligible fragment is sent to the model its privacy tier routes to; INTIMATE stays local. A call that fails writes no verdict. With no reachable model the pass refuses and still runs the free privacy-tier pass. |

`creek process` classifies the same way. With no reachable model it ingests and writes the fragments, tiered and unclassified, stops before linking, and exits `1` saying classification needs a model. There is no `--no-llm`.

```bash
creek classify --vault ~/Obsidian/Creek-Vault --method llm
```

A vault classified before #2157 may still carry `classification_method: rules`. Nothing writes it any more; such a fragment is re-classified by the next `creek classify` (it is not preserved the way `llm` and `manual` are), and the owner-triggered reset (`creek reset-stand-ins`, or `POST /v1/stand-ins/reset`; [#2163](https://github.com/Geoffe-Ga/Creek-Vault/issues/2163)) clears it now, with the keyword praxis pages, decisions, paradoxes, voice notes and voice profiles the removed stand-ins wrote. Preview with `--dry-run` first.

## What gets written

For each fragment the classifier appends frontmatter like:

```yaml
classification:
  frequency: F1              # one of F1..F10 (APTITUDE)
  phase: rising              # rising | peaking | withdrawal | diminishing | bottoming_out | restoration
  mode: inhabit              # inhabit | express | collaborate | integrate | absorb
  orientation: do            # do | feel | do_feel
  dosage: medicine           # medicine | toxic | ambiguous
  register: confessional     # confessional | analytical | playful | prophetic | instructional | raw | conversational
  confidence: 0.82
  method: llm                # llm | manual
  classified_at: 2026-04-28T17:30:00Z
privacy:
  tier: personal             # open | personal | intimate
  reasoning: "Mentions financial detail; default-personal."
classification_reasoning: |  # FEAT-017: present only for --method llm at open/personal tiers
  This is F3 because the operator owns the decision; rising phase because the
  energy is accelerating into commitment; express mode because the speech is
  outward; analytical register and forming confidence.
```

Classification never decides how private a fragment is. A fragment is `personal` unless you mark it `open` or `intimate`, and a pass only fills in a tier that is missing ([ADR-0021](architecture/ADR/0021-the-owner-sets-the-privacy-level.md)).

## The two-step LLM pipeline (FEAT-017)

`--method llm` runs use a chain-of-thought prompt that asks the model first for a short reasoning trace, then for the YAML tuple. The classifier splits the response into:

- a **reasoning preamble** persisted as `classification_reasoning` in fragment frontmatter (truncated to 400 characters) for `open` and `personal` tiers, and
- a **YAML payload** whose fields drive the standard `classification:` block.

For `intimate`-tier fragments the reasoning preamble is **never** stored in the fragment file. The full trace lands in `<vault>/00-Creek-Meta/Processing-Log/classify-llm-trace.jsonl` — gitignorable per FEAT-019, so vault sharing cannot leak intimate-tier model traces.

A local model gets more help, because a small one copies a filled-in example and now and then breaks the YAML. The prompt shows blanks to fill, and Ollama holds the answer to a JSON shape in which every dimension can only be one of its own values and the reasoning comes first.

The prompt also embeds a **few-shot example block** sampled deterministically per fragment ID from `creek/classify/examples/<dimension>.yaml`. Same fragment → same examples on every re-run (reproducible classifications); different fragments rotate through the corpus.

### Default-unclassified bias

The new prompt asks the model to emit a `confidence_scores` map alongside its picks:

```yaml
confidence_scores:
  mode: 0.7
  orientation: 0.4
  dosage: 0.9
```

For **Mode**, **Orientation**, and **Dosage** specifically, any reported confidence below `LLMConfig.unclassified_threshold` (default `0.55`) downgrades the model's pick to `unclassified` rather than guessing. **Frequency**, **Phase**, and **Voice Register** are not gated by this bias — they are more stable signals empirically and using them is the point of running an LLM pass.

A **Phase** and a **Dosage** describe the writer, so they need the writer in the text. Before it names them, the model copies the words that show how the writer is. A how-to, an explanation or an argument often has none, and then both stay `unclassified`. They also do when the copied words aren't in the text.

Per-fragment LLM classification is inherently noisy. The reliable wavelength signal is the **weekly aggregation** of many fragments (consumed by the `creek state` audit report in FEAT-006/007), not any single-fragment certainty.

### Recommended model floor

Mistral via Ollama and Haiku via Anthropic are too small for reliable 7-dimensional picks on subtle content. Reach for **Sonnet** (`claude-sonnet-4-6`) when classification quality matters. The prompt itself is model-agnostic; only the achievable agreement rate changes.

## Configuration

The relevant sections of `<vault>/00-Creek-Meta/creek_config.yaml` are `classification` (`ClassificationConfig`) and `llm` (`LLMConfig` — top-level, not nested):

```yaml
classification:
  auto_classify_sources: [claude, chatgpt, discord]
  human_review_sources: [journal]

llm:
  provider: ollama                       # or "anthropic"
  model: mistral                         # optional; omit for the provider default
  batch_size: 50
  unclassified_threshold: 0.55           # FEAT-017: bias for Mode / Orientation / Dosage
```

The model provider and model for each stage come from `llm:`; there is no keyword classifier to tune (#2157).

## Calibration (FEAT-017b)

Per-fragment LLM classification is noisy. To turn that noise into a gauge an operator can act on, `creek classify --calibrate` runs the configured LLM against a hand-labelled fixture and prints per-dimension agreement rates:

```bash
creek classify --calibrate
```

The examples come with Creek (`creek/classify/examples/calibration_set.yaml` in the source). To point at a custom fixture, pass `--calibration-fixture`:

```bash
creek classify --calibrate --calibration-fixture path/to/my_fixture.yaml
```

The shipped fixture carries ≥30 hand-labelled entries covering every Frequency, Phase, Mode, Orientation, Dosage, and Voice Register value. Re-label entries or add to the set as your corpus's tone drifts.

Add `--enforce-floors` to exit non-zero when any dimension regresses below the FEAT-017 floor — drop this in CI on PRs that touch `creek/classify/`:

```bash
creek classify --calibrate --enforce-floors
```

### Default per-dimension floors (`creek.classify.calibration.DEFAULT_FLOORS`)

| Dimension       | Floor | Rationale |
|-----------------|------:|-----------|
| Frequency       |  60%  | F1..F10 is high-cardinality but the values are well-separated. |
| Phase           |  60%  | Six values, fairly stable signal. |
| Mode            |  40%  | Subject to the FEAT-017 unclassified bias; lenient on purpose. |
| Orientation     |  40%  | Three values but the boundary is fuzzy in real text. |
| Dosage          |  40%  | Medicine / Toxic / Ambiguous is genuinely hard from the body alone. |
| Voice Register  |  75%  | Most stable signal — the tone usually leaks into the first sentence. |

These are starter values calibrated for the v1.0 prompt + few-shot set against Sonnet. A model swap or a major prompt edit warrants re-running the calibration to re-baseline. Adjust `DEFAULT_FLOORS` in the source rather than monkey-patching it at runtime.

### Cadence

- **PR-time (CI):** the calibration code is exercised by `tests/test_calibration.py` against a deterministic stub so the scoring mechanism itself can never silently regress. Real-LLM calibration is operator-run because CI does not carry API keys.
- **Operator-run (`--calibrate`):** run after every prompt edit, every fixture addition, every model swap. Compare the new per-dimension rates against the prior run committed in the fixture.

## Short chat messages are joined first

"ok, tomorrow then" says too little to be sorted. So `creek classify`, `creek sync` and `creek process` first join short messages that belong together into one note, and sort that ([ADR-0023](architecture/ADR/0023-join-short-chat-messages-before-sorting.md)). The run says `Joined 12 short messages into 4 notes.`

**What is joined.** Messages of at most 60 words that follow each other in one Discord, Claude or ChatGPT conversation, no more than 60 minutes apart, on one day, from one file, at one privacy level. A joined note has at most 300 words. A longer message or somebody else's stands between its neighbours and keeps them apart. In a chat with an assistant the answer does that, so little is joined there.

**What you get.** The messages word for word, in order, under one heading, at the privacy level they had. `joined_from` in the front matter lists each message's id, time and a hash of its text, and `aliases` its old file name, so links still work. The messages' own files are removed once the joined note was written and read back.

**What is left alone.** A message that is sorted, in a thread, linked from a page outside `01-Fragments`, moved, or that you have edited, tagged or given a line of your own. So is one the secret scan flagged. Where Creek can't tell, it doesn't join. A file more than two minutes newer than its import counts as edited, so notes from a restored backup may be left alone too.

Joining happens once. A joined note is never joined again, and later messages become a new note. Importing the same chats again adds nothing. Erasing one message [erases the whole joined note](cleaning-and-purge.md#creek-purge-fragment).

To sort every message by itself, set `classification.join_short_chats: false`.

## A note that changes phase

A note gets one phase. An essay that starts in a burnout and ends in recovery has two, and either one alone is wrong for half of it. With `classification.reatomize: true` in the config, or `creek classify --reatomize` for one run, Creek looks for that:

1. It asks the model how the writer is in each passage, with the writer's own words from that passage. Words that aren't there don't count.
2. Where the phase changes, it cuts the note into parts and sorts each part by itself.
3. When the parts come out with different phases, they are written as notes of their own, "Title (1 of 3)" and so on. The note itself stays as it is, lists its parts under `child_ids`, and leaves its phase and dosage to them. When they don't, nothing is written.

Each part has the feelings, hashtags and practice that are in its own words. Tags that aren't in the note's text are kept on all of them.

A note in one phase, or with none, stays whole. So does a chat message, unless you add `--reatomize-direction split`. A note whose answer names no frequency is split at its headings and paragraphs instead, down to sentences when that doesn't help.

Notes that were sorted before are left as they are. To look for turns in those too, add `--force`, which sorts everything again.

Sorting never removes or replaces a part, whatever the flags: they are yours to change. A note that has all its parts keeps them. To have it cut anew, after writing in it for example, delete its parts and run with `--reatomize --force`. If you delete only some, that brings those back.

When a call fails, or a part can't be written, the note gets no verdict and stays whole. The run counts it, and the next one tries again. (Of a note that is split at its paragraphs, only the paragraph whose call failed waits for the next run.) A run that is broken off in the middle of a cut leaves the parts it had written, and the next one adds the rest. If you have written in one of those in the meantime, or the note now turns elsewhere, the note stays whole and the part stays where it is.

A note with a part marked `intimate` is sorted by the model for intimate notes, whatever its own mark.

The parts follow their note. `creek purge` erases them with it, and an edit to the source removes them, so the next run sorts the note again as it now reads. A part that you wrote in, tagged, commented on or moved is set aside in `10-Liminal/Orphaned` instead. If you had marked a part `intimate`, the edited note takes over that mark, because its new text can hold the same words. You can loosen it again by hand.

It is off by default. A note of more than one paragraph costs one more call to the model, and one that seems to turn a call for each part, also when it stays whole in the end.

## The review queue

Fragments from `human_review_sources` (and any the operator flags) are listed in the **review queue**:

```bash
creek review --vault ~/Obsidian/Creek-Vault
```

`creek review` prints a TUI of pending fragments, lets you accept / override / defer each one, and writes the human decisions back to frontmatter as `method: manual`. Manual decisions are stable across re-classification — `creek classify` will not overwrite a `method: manual` field unless you pass `--force`.

## Crash recovery and resume (OPS-001)

LLM classification of a 10k-fragment vault takes hours. To make a partial run survivable, `creek classify` writes each fragment back to disk **the moment the LLM call returns** — not at end-of-batch. If the process is killed (laptop closed, network blip, OOM), every fragment classified up to that point keeps its result on disk.

Re-running `creek classify --method llm` after a crash is therefore the resume command — there is no separate `--resume` flag. The engine skips any fragment whose `classification_method` is already `llm` (or `manual`); only fragments still unclassified (or carrying a legacy `rules` stamp) are sent to the provider. This means you do not pay the Anthropic provider twice for the same fragment.

Pass `--force` if you genuinely want to re-classify everything (for example, after a model upgrade).

The engine also appends each classified fragment ID to `<vault>/00-Creek-Meta/Processing-Log/llm-progress.jsonl` for observability (newline-delimited JSON, one `{"id": ...}` object per line). The file is informational — the per-fragment frontmatter is the source of truth.

## Failure modes and the documented contract (GAP-008)

These are the dynamic failure modes the engine handles, and what each looks like to the operator:

| Failure | Contract | Observable |
|---------|----------|------------|
| **Ctrl-C / SIGTERM mid-run** (laptop sleep, container reclamation, manual abort) | Per-fragment frontmatter is fsync-implicit through `Path.write_text`; the progress JSONL line is written atomically (O_APPEND, single short `write`). On exit, every line in `llm-progress.jsonl` is well-formed JSON. | `KeyboardInterrupt` propagates; the next `creek classify --method llm` resumes from where it stopped. Test: `tests/test_classify_engine_interrupt.py`. |
| **LLM transport failure** (Anthropic 5xx, Ollama connection refused, timeout) | The orchestrator retries up to `MAX_RETRIES` with a `RETRY_DELAY` sleep between attempts, logging a `WARNING` per attempt (`[fragment=<id> path=<source> provider=<provider>] Classify attempt N/M failed for '<title>': <error>`). After the final retry it logs `All N retries exhausted for '<title>' — returning unchanged` at `ERROR` and returns the fragment with its existing (probably `unclassified`) classification. The run continues; the fragment is left in the review queue for re-classification on the next run. | The fragment file on disk is **not** stamped with `classification_method: llm`, so the next run will retry it. The progress JSONL only records successful classifications. Tests: `tests/test_classify.py::TestClassify::test_5xx_response_returns_unchanged_with_warning` and `::test_returns_unchanged_after_all_retries`. |
| **Embedding model load failure** (first run, no network; corrupt cache; torch import error) | `EmbeddingLinker.load_model` raises `EmbeddingModelUnavailableError` with a message that names the configured model and points at the remediation (`creek link --method embeddings` on a host with network access). The underlying exception is preserved as `__cause__`. | `creek link` exits non-zero with the typed error; the operator sees the model name and the remediation in the error, not a torch stack trace. Tests: `tests/test_embeddings.py::TestLoadModelFailure`. |
| **Encrypted / corrupt PDF passed to the document ingestor** | The ingestor logs a `WARNING` and skips the file; the run continues. | The file does not appear in the vault; the run summary reports it as skipped. (No GAP-008 test added — covered by existing ingestor-failure-mode coverage in `tests/test_ingest_failure_modes.py`.) |

If you encounter a failure mode not listed here that surfaces as a stack trace rather than an actionable error message, that's a bug — file an issue with the `BUG-*` prefix and the failing command output.

## LLM provider details

### Ollama (default, local)

Make sure `ollama` is running and the model is pulled:

```bash
ollama serve &
ollama pull mistral
```

Configure the model name in `LLMConfig.model` (when unset, Ollama defaults to `mistral`). Latency on a CPU is ~2–4 s per fragment; expect a few hours for a vault of 10k fragments.

### Anthropic API (opt-in)

Set `LLMConfig.provider: anthropic` and export `ANTHROPIC_API_KEY`. Set `LLMConfig.model` to the canonical model ID — `claude-haiku-4-5-20251001` for cost-sensitive runs, `claude-sonnet-4-6` for higher accuracy.

The Anthropic path is **not** the default — opt in deliberately. Cost on a 10k-fragment vault is roughly $1–3 with Haiku, $10–30 with Sonnet.

## Privacy tiers in detail

| Tier       | Default fields shown | Default fields redacted | Use case |
|------------|---------------------|-------------------------|----------|
| `open`     | All                 | Patterns from `RedactionConfig` | What you marked public. |
| `personal` | All                 | + named entities, locations, financial detail | Everything you haven't marked. |
| `intimate` | Title + tags only   | + body                  | What you marked intimate. |

Generation flows (`mine`, `draft`, `report`, `skills`) honour the tier via the shared filter in `creek/classify/privacy_filter.py`: `intimate` fragments are excluded by default; `personal` fragments are included with their body replaced by a title-only summary, except in a draft written by a model on this computer, which reads them in full ([Local-first ergonomics](generation.md#local-first-ergonomics)); `open` (or `public`) fragments pass through unredacted. Override with `--include-tier {open,personal,intimate,all}` if you genuinely want a richer scope; any value above the default writes an audit entry to `<vault>/00-Creek-Meta/audit/privacy.jsonl`.

### Setting a tier

- **One file:** put `privacy_tier: open`, `personal` or `intimate` in its own
  front matter before you import it, or in the fragment's afterwards.
- **A whole import:** `creek ingest --type markdown --input ~/diary --tier intimate`.
  A file whose own front matter is more private keeps its mark.

A mark on a note covers the parts it was split into (`--reatomize`): they are read as
at least as private from then on, and the next classify pass writes the mark into
their files. A mark on a part leaves the note as it is, until the note's source is
edited: the parts go then, and the note takes over the strictest of their marks. To make
a note less private, change its parts as well.

Nothing but those marks moves a tier: not a classify pass, not `--force`, and not what
an edited text says. Until 2026-12-23 Creek raised fragments to `intimate` by itself, from a
journal source, a list of recovery words or a confessional voice. Fragments it
raised stay `intimate`, because the vault never recorded who set a tier; change
`privacy_tier` in any you want lower. `creek classify --retier`, which re-ran that
rule over a vault, is gone.

### Attribution and the voice corpus

`privacy_tier` is one of two axes that decide whether a fragment may feed the voice proxy; the other is `source.author`. `Fragment.voice_proxy_eligible` is `True` only for `self`-authored, non-`intimate` fragments. AI-chat ingests are split per turn (see [ingestion](./ingestion.md#ai-chat-attribution-per-turn)): the human turn is `self` and eligible; the AI turn is `author=ai` with `voice_weight=0.0` and is excluded. Among eligible fragments, the audience-weighting model then grants `open` work more authority than `personal` (see [generation](./generation.md#voice-fidelity-feat-040)).

## Re-classifying after taxonomy changes

Re-run with `--force` so the model re-classifies every fragment:

```bash
creek classify --vault ~/Obsidian/Creek-Vault --method llm --force
```

`--force` replaces `method: manual` decisions too. Every fragment you reviewed by hand gets the model's verdict and the model's `classification_method`, and there is no way back. To keep your reviewed fragments, leave `--force` off: without it, a `manual` fragment is never touched.
