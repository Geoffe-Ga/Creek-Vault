# Model-capacity harness

Issue [#1850](https://github.com/Geoffe-Ga/Creek-Vault/issues/1850). The
harness measures whether a local model can serve `creek.reflect` inside the
published request deadline on a given allocation. It also models what that
allocation costs per account-month.

It gathers evidence. It does not take the D04 decision
([`../../docs/decisions/2026-10-06-d04-local-model-capacity-envelope.md`](../../docs/decisions/2026-10-06-d04-local-model-capacity-envelope.md)).
It never changes a runtime default.

Run it through the wrapper:

```bash
./scripts/bench.sh reflect --out report.json            # hermetic fake mode
./scripts/bench.sh reflect --provider pool \
    --model gpt-oss-120b --pool-identity vendor/gpt-oss-120b@v3 \
    --out pool-report.json                              # hermetic fake pool
./scripts/bench.sh cost --price-file prices.json --out cost.json
./scripts/bench.sh reflect --help                       # every flag
./scripts/bench.sh pipeline --fragments 13000 --out pipeline.json
```

`pipeline` is a separate measurement — the classify and link passes, not the
model — described in [Pipeline capacity](#pipeline-capacity).

Exit codes:

| Code | Meaning |
|---|---|
| `0` | Success. |
| `2` | Refused. A fixed message names the flag or field; it never echoes the value. |
| `1` | Any other failure, named by exception type only. |
| `3` | `pipeline --envelope` only: the run finished outside the envelope. Each breach is named on stderr; the report is still written. |

## What a run does

Every trial calls the real `reflect_tool` with the production care guard and an
`open` ceiling. The vault it reads is a **synthetic corpus**, written into a
fresh temporary directory and deleted when the run ends. The corpus is seeded,
byte-stable, and built from a neutral vocabulary. The harness refuses any root
that is not an empty directory under the system temp directory, so it can never
read or write a real vault.

The run is made of four sweeps:

| Sweep | Flags | What it answers |
|---|---|---|
| cold/warm | `--cold-trials`, `--warm-trials` | Each cold trial evicts the model (`keep_alive: 0`) first. Warm trials run with it resident. |
| context | `--context-sizes 512,2048` | Latency and token cost at each entry size, in words. Sizes are refused unless size + a 4,352-token prompt-overhead allowance + `--num-predict` fits in `--num-ctx` (`tokens_per_reflection.prompt_overhead_tokens` reports whether that allowance is still a ceiling). Words can tokenize to several tokens, so a size that passes can still overflow; a live run reports that trial as `context_overflow` (from Ollama's `prompt_eval_count`), never `ok`. |
| concurrency | `--concurrency 1,2,4` | Runs `N` reflections in flight together on `N` threads, the way `/v1` serves reads. |
| idle | `--idle-cycles`, `--idle-seconds` | Evict, wait, then resume. |

After the sweeps, one **untimed** turn per model-calling surface measures what a
reflection *costs* rather than how long it takes. See
[Measured tokens per reflection](#measured-tokens-per-reflection).

## Modes

### `--mode fake` (default)

A deterministic local fake answers every prompt. No model, key or network is
involved. Grounding defaults to `none` here, because the fake
answers every prompt the same way and could not place an entry. The latency a fake run reports is the harness's
own overhead, which is a useful floor.

### `--mode live`

A live run drives an operator-supplied Ollama at `--ollama-url`. It needs
`--model` and `--digest` (`sha256:<64 hex>`, read from `ollama list` /
`/api/tags`). It also needs `--git-sha`, which `bench.sh` fills in from the
checkout. The harness refuses to run in these cases:

- if the served weights' digest differs from `--digest`;
- if `--model` is an Ollama cloud-offload tag (`*-cloud`, `*:cloud`), which a
  local daemon forwards off-host;
- if `--ollama-url` does not resolve only to loopback or private addresses,
  unless you pass `--allow-remote-host`. The report records the result as
  `run.endpoint_scope` (`loopback`, `private` or `remote`);
- if the provider is registered as cloud, or a built model callable does not
  declare itself local.

These checks establish where requests are *addressed*. They cannot see what a
runtime at a local address does next. A self-hosted proxy that forwards
elsewhere would pass, so point the harness only at a runtime you operate.

Every request pins `options.num_ctx`. Production does not pin it today; whether
it should is B05's call. Live grounding defaults to production, which asks
the model one short extra question to place each entry; a trial's tokens and
generation time count both calls.

### `--provider pool`

The shared confidential warm-inference pool
([ADR-0016](architecture/ADR/0016-shared-confidential-warm-inference-pool.md),
selected as option O5 — the vendor-attested confidential pool). Pool mode
answers issue #1892 and ADR-0016 Decision 7: the harness could only measure
Ollama, and the thing a cohort decision rests on is the pool.

It is **hermetic by default**: `--provider pool` without `--mode live` drives
an in-process fake pool over the real client, so every sweep and every refusal
path runs with no vendor contacted and nothing billed (Decision 4 records that
the owner authorizes *no spend yet*). The live run against a real vendor is a
separate, owner-gated issue (#1899).

| Flag | Meaning |
|---|---|
| `--provider pool` | Measure the pool instead of Ollama. |
| `--pool-url` | The pool endpoint. A public address needs `--allow-remote-host`. |
| `--pool-identity` | The identity every request names and every answer must echo. Required. |
| `--pool-vendor` | A short label for whose pool was measured. Required for a live run; `fake` otherwise. |
| `--model` | The model the pool must serve and echo. |
| `--digest` | The **attested measurement-set digest**, not a weights digest: a vendor publishes no blob digest (Decision 3 item 2). Required for a live run. |

What pool mode refuses, each before a prompt is sent and with exit 2:

- a pool whose identity listing advertises anything but `--pool-identity`
  (Decision 1 item 1, T1);
- a pool whose attestation does not verify, or attests a measurement set
  other than `--digest`;
- a pool that does not serve `--model`;
- a `*-cloud` / `*:cloud` model tag, in pool mode as everywhere else;
- a `--pool-url` that resolves to a public address without
  `--allow-remote-host`.

A vendor pool *is* remote, deliberately (Decision 6): with the opt-in the run
proceeds and the report records `endpoint_scope: remote`, and
`host.describes_model_host` is then false. Two outcomes join the closed
vocabulary for it: `rate_limited` (the pool refused admission, 429) and
`insufficient_quota` (the vendor key's cap is spent, 429 and not transient —
Decision 3 item 4). Both are errors, never fast successes.

Two things the client cannot do, and says so rather than guessing:

- **it cannot evict a pool.** Warm weights are what a pool is for, so a
  "cold" pool trial measures a vault process with no cached prefix
  against warm weights.
- **it cannot see the pool's resident size.** There is no `/api/ps` on a
  pool, so `trials[].model_resident_bytes` is `null` for every pool trial.

The pool is never an INTIMATE destination (Decision 5). The harness runs the
synthetic corpus at the `open` ceiling and acquires no path that could route
INTIMATE content.

One logging note: `httpx` writes its own request line, endpoint URL included,
on the `httpx` logger at INFO. The harness configures no logging, and the
report carries neither the URL nor the host — but if you turn INFO logging on
yourself, your log, unlike the report, is not content-free.

The live smoke test is opt-in and is never run in CI:

```bash
CREEK_BENCH_OLLAMA_URL=http://127.0.0.1:11434 CREEK_BENCH_MODEL=mistral:7b \
CREEK_BENCH_MODEL_DIGEST=sha256:... ./scripts/test.sh --live -k bench
```

## Reading the report

The report is JSON and **content-free**. It holds only enums, numbers and
pattern-constrained identifiers: no prompt, no entry text, no model output, no
hostname and no path. Tests enforce this with a canary and with a walk of the
JSON schema.

| Field | Meaning |
|---|---|
| `schema_version` | The version of this shape, `2`. It moves whenever a field or a closed vocabulary does; a report of another version is refused, not read. See below. |
| `run.provider` | `fake`, `ollama` or `pool`. A pool run also records `run.pool_vendor` and `run.pool_identity` — an identity, never a destination. |
| `run.weights_digest` | The digest of the model weights served, from `--digest`. `null` for the pool. |
| `run.measurement_set_digest` | The attested measurement-set digest a **pool** run pinned, from `--digest`. `null` for every other provider. |
| `host` | Capacity facts (CPUs, RAM, kernel, free disk) of the machine the **harness** ran on (`scope: harness`). `describes_model_host` is true only when the model ran there too: fake mode or a loopback endpoint. Free disk is from `--model-store-path` when given (`disk_scope: model_store`), otherwise from the harness's temp directory (`harness_temp`). |
| `budget_seconds` | `min(limits.DEFAULT_TIMEOUT_SECONDS, OllamaProvider.REQUEST_TIMEOUT)`. Grounding and generation share this one budget. It is the deadline **this process** enforces; ADR-0016 R2's four budgets are in `budgets`. |
| `per_sweep.<sweep>.latency` | p50 and p95 over **ok** trials; the error rate over all trials; `generation_p95_s`, the model call's share; `ttft_p95_s`, the p95 time to first token over the trials whose backend reported one (`null` when none did). |
| `per_sweep.<sweep>.throughput`, `…per_phase.<phase>.throughput` | Output tokens per second — `basis`, `count`, `excluded_count`, `tokens_per_second_p50`, `tokens_per_second_p95`. See the budget section below for why a fake run's figures are `null`. |
| `budgets` | ADR-0016 R2's named budget table. See below. |
| `per_sweep.<sweep>.per_phase` | The same aggregates and a verdict per residency phase (`cold`, `warm`, `resume`), so a slow cold start is not hidden inside many warm trials. |
| `per_sweep.<sweep>.verdict` | The worse of its phases. A phase `fits` only when p95 ≤ budget **and** no trial failed; trials that all failed are `exceeds`, not missing data. |
| `verdict` | Any `exceeds` dominates. `insufficient_data` means nothing was measured. **This is the per-sweep verdict against `budget_seconds` only** — R2 is answered by `budgets.verdict`, separately, because a run can sit well inside the shed deadline while measuring nothing R2 asks about. |
| `capacity` | The largest concurrency level that fits, together with every level below it. It is compared against `/v1`'s admission caps (`DEFAULT_MAX_CONCURRENCY`, `DEFAULT_MAX_PER_CONSUMER`). It reports and changes nothing. |
| `trials[].outcome` | One of `ok`, `timeout`, `oom`, `disk_full`, `provider_unavailable`, `context_overflow`, `rate_limited`, `insufficient_quota` or `error`. The last two are pool-only (ADR-0016 Decision 3 item 4). |
| `trials[].model_resident_bytes` | The model's size from `/api/ps`. This is the runtime's figure, not the harness process's RSS. Always `null` in pool mode: a pool does not publish it. |
| `trials[].ttft_s` | Seconds from the start of the model call to its first token, as a streaming backend reported them, or `null` when the backend does not stream. `null` is "unknown" — never "instant", never "as slow as the whole call". |
| `trials[].prompt_tokens` / `output_tokens` | What the provider reported for that trial, or `null` when it reported nothing. Never derived. |
| `trials[].token_basis` | Where that trial's counts came from, travelling with the counts. Only `provider_reported` may feed a tokens/s figure. |
| `trials[].max_output_tokens` | The output ceiling `reflect_tool` asked the factory for, captured at the model seam. |
| `per_sweep.<sweep>.tokens`, `…per_phase.<phase>.tokens` | Measured prompt and output tokens over the **ok** trials of that group: p50, p95, mean, max, plus `reported_count`, `unreported_count` and `output_cap_exceeded_count`. |
| `tokens_per_reflection` | The run-level measured token block. See below. |
| `quality_score` | The voice-fidelity eval's per-dimension scores, rubric version, seed and verdict ([#1898](https://github.com/Geoffe-Ga/Creek-Vault/issues/1898)), or `null` for a capacity-only run. See below. |

**Comparing digests.** Two reports with the same non-null `run.weights_digest`
ran the same weights. Two with the same non-null `run.measurement_set_digest`
ran against the same attested pool build, which says nothing about its weights.
Exactly one of the two applies to any provider, so no rule about `run.provider`
is needed: the comparison that would mislead has no shared field to make it
with. Before version 2 both lived in one `run.digest`
([#1915](https://github.com/Geoffe-Ga/Creek-Vault/issues/1915)).

**Which version covers what.** `schema_version` is the report's shape: every
field, whether it is required, its type, and every closed vocabulary. Additive
changes count. `run.harness_version` is the program that wrote it, and its major
version equals `schema_version`. `tests/bench/report_surface.json` records the
shape beside the number, and a test fails when either moves without the other.
A version-1 report is refused with exit 2 naming `schema_version`: re-run it.

## Latency budgets: ADR-0016 R2's named table

R2 states four budgets, not one. The harness reports each as its own row in
`budgets.rows`, with its limit, the value judged against it, and its own
verdict — never collapsed into a single pass.

| Row | Limit | Source | Judged against |
|---|---|---|---|
| `server_shed_deadline` | `min(DEFAULT_TIMEOUT_SECONDS, OllamaProvider.REQUEST_TIMEOUT)` | `code` | p95 over **every** trial |
| `vault_first_byte_window` | 10 s | `documented_constant` | Representative reflection p95 |
| `vault_reflection_p95` | 25 s | `adr_0016_r2` | Representative reflection p95 |
| `machine_wake_within_client_deadline` | 30 s − 25 s = 5 s | `documented_constant` | p95 of the **cold and resumed** trials, which are the wake-bearing ones |
| `pool_generate_p95` | 10 s | `adr_0016_r2` | `generation_p95_s` of the concurrency sweep's **level-4** trials at R2's prompt size |
| `pool_ttft_p95` | 2 s | `adr_0016_r2` | `ttft_p95_s` of that **same** group |

"Representative reflection p95" means the **`cold_warm` and `idle` sweeps
only**. Those are the two that issue one reflection at a time, so each trial's
wall clock is that reflection's own — which is what R2 budgets, "cold and
warm".

Both stress sweeps are excluded, symmetrically and for the same reason. The
`context` sweep walks input size up towards `num_ctx` to find where the window
breaks, so it times entries production never sends. The `concurrency` sweep
runs `level` reflections simultaneously and every `latency_s` is wall clock, so
a level-4 trial carries the queueing delay of its three siblings — a figure
that answers "how does this behave under load", not "how long does a reflection
take". Naming either p95 `vault_reflection_p95` would publish a stress result
as the production figure. Both are still judged, in their own `per_sweep`
verdicts and against the deadline this process enforces.

**`server_shed_deadline` is the exception: it is judged over every trial.** It
is the deadline this process actually sheds on, and a context-sweep reflection
is shed by it exactly like any other. Scoping it to the representative
reflection would let it read `fits` at 4 s beside a `per_sweep.context` verdict
of `exceeds` for the very same number — and this is the row a reader quotes,
because it is the one whose `source` is this repository's code.

**The wake row is judged against what is left *beside* the vault budget.** R2
says Machine wake "must fit beside that 25 s inside adepthood's 30 s" — beside,
not inside — so the limit is `ADEPTHOOD_TOTAL_DEADLINE_SECONDS −
R2_VAULT_P95_SECONDS`, derived from both so a change to either moves it.
Judged against the full 30 s, a 14 s wake-bearing trial read "Machine wake fits
inside adepthood's client deadline", which is false the moment the reflection
it precedes spends its own budget. The measured value is the wake-bearing
trial's *total* latency rather than an isolated wake — the harness cannot
separate them — so this is a deliberately conservative proxy.

**R2 states the pool budget under two conditions, and both are disclosed.**
"pool generate p95 ≤ 10 s for a 2,500-token prompt and 128 output tokens at
concurrency 4" is a claim about a level *and* a prompt size.
`budgets.pool_level_measured` says whether the concurrency sweep requested
level 4; `budgets.pool_prompt_size_measured` says whether the trials feeding
the row reported a prompt of `R2_POOL_PROMPT_TOKENS` (2,500), within
`R2_POOL_PROMPT_TOKEN_TOLERANCE` (±10%), from a `provider_reported` basis — a
byte upper bound is not a token count. `Workload.query_words` defaults to 64,
an order of magnitude under R2's prompt, so when the condition is unmet the
row is `insufficient_data` rather than a pass earned on a smaller prompt.

**No backend creek-tools ships today reports a time to first token**, so
`pool_ttft_p95` is a gap in every configuration currently available. Neither
the Ollama client nor the fake implements `FirstTokenReporting`'s streaming
figure. The row stays `in_force` and reports `insufficient_data` rather than
being quietly dropped: [#1899](https://github.com/Geoffe-Ga/Creek-Vault/issues/1899)'s
pool client is what will answer it. A `null` `ttft_s` is "unknown" — never
"instant", which is also why a negative figure from a skewed clock becomes
`null` rather than `0.0`.

Each pool row draws on two groups. **Any** failed trial at level 4 makes both
rows `exceeds`, whether or not its prompt size is known: a trial that timed out
or ran out of memory has no usage record, so requiring one would hide the
failure. The **measured** value comes only from the trials confirmed at R2's
prompt size. Neither group is every trial in the run: judged that way, one
deliberate out-of-memory in the context sweep published a `pool_ttft_p95` row
reading "limit 2.0 s, measured 1.0 s, verdict `exceeds`".

**Which budget is code-derived and which is ADR-derived.** `source: code`
means the limit is read through its module or class at call time, so patching
`limits.DEFAULT_TIMEOUT_SECONDS` moves both the limit and the verdict.
`documented_constant` means the number is stated by code in *another*
repository — adepthood's `creek_vault_client.py` — which this process cannot
import, so it is recorded here as a constant, composed the way its source
composes it. `adr_0016_r2` means the ADR states it and no code anywhere does.

**The 10 s first-byte window is what binds today.** R2 names its own
prerequisite: adepthood must widen `_post_reflection`'s phase budgets to its
30 s deadline with `_widened_phase_budgets`, as the cold embedding call
already is. It has not happened —
[#1903](https://github.com/Geoffe-Ga/Creek-Vault/issues/1903) sequences it,
and it is adepthood's own issue. Until then `_post_reflection` runs on the
pooled client whose `httpx.Timeout` `read` phase is
`_VAULT_TIMEOUT_SECONDS = 10.0`, `/v1/reflections` is not streamed, and
Machine wake is **inside** that window rather than beside it.

So the harness reports the 25 s budget and judges against the 10 s one:

- `budgets.binding_budget` names the budget production enforces
  (`vault_first_byte_window` today, `vault_reflection_p95` once widened);
- `budgets.phase_budgets_widened` records which world the run was judged in;
- `in_force` is `false` on the 25 s row, and `budgets.verdict` is the worst
  verdict **among the rows in force only**.

**A green `vault_reflection_p95` row is therefore not a pass.** It says the
measurement would fit a budget production does not yet allow. The row that
decides anything today is `vault_first_byte_window`.

**No row here is a production guarantee — no run this harness can execute
today is a production run.** A `fake` or `loopback` run times this process on
this machine. A `private` or `remote` run times somebody's dev box:
`bench --mode live --ollama-url http://192.168.1.50:11434` reaches a model off
this host and still dials no pool, wakes no Fly Machine and includes no
attestation round trip. So the endpoint scope cannot license a production
claim, and nothing in the table tries to. The run that would is the capstone
child, [#1899](https://github.com/Geoffe-Ga/Creek-Vault/issues/1899), and
ADR-0016 Decision 4 authorizes **no spend** for it.

`budgets.model_off_harness_host` records only the narrow fact its name states —
whether the measured model ran somewhere other than the host whose capacity
`host` describes. It is the exact complement of `host.describes_model_host`,
taken from that field rather than re-derived, so the two can never disagree,
and it licenses nothing beyond itself.

**A failure outranks a fast p95.** Each row applies `MAX_FIT_ERROR_RATE = 0.0`
before it compares anything: a group containing one timed-out, OOM, disk-full
or model-unavailable trial is `exceeds` even when its p95 is inside every
budget. That trial is a reflection the user did not get, however fast it
failed. With no failures, a `null` measured value is a genuine gap —
`insufficient_data`, never a pass. That is what a run reports when nothing
streamed (`pool_ttft_p95`), when concurrency 4 was never requested
(`pool_generate_p95`, and `pool_level_measured` is then `false`), or when no
cold or resumed trial ran (`machine_wake_within_client_deadline`).

### tokens/s, and when it is refused

`throughput` carries output tokens per second, and it is computed **only from
`provider_reported` counts**. A `byte_upper_bound` count bounds *bytes*, so
dividing it by a measured generation time yields an upper bound on throughput
wearing a measurement's clothes — and an upper bound flatters the backend,
which is the one direction a capacity figure must never err in. Such samples
land in `excluded_count`, the figures stay `null`, and `basis` says which bound
was refused. This is the same rule
`creek_mcp/provisioning/pool_bundle.py`'s `size_pool_caps` applies to the cost
side.

So **a `--mode fake` run reports `tokens_per_second_p50` and
`tokens_per_second_p95` as `null`** with `basis: "byte_upper_bound"` and a
non-zero `excluded_count`. That is the correct result, not a gap in the
harness: the fake has no tokenizer, so it can state a rate over bytes or
nothing, and nothing is the honest option. A citable rate needs a pinned local
runtime or the live pool run.

Note also that `tokens_per_second_p95` is the **favourable** tail — the run's
fastest generation, not its worst. A latency budget is judged on
`latency.p95_s`; throughput p95 is never the figure to promise against.

## Measured tokens per reflection

ADR-0016 sized every cost figure from one unmeasured planning assumption:
**2,500 prompt tokens and 128 output tokens per reflection**. The pilot's
monthly ceiling, the per-1,000-reflections cost and the per-activation
vendor-key cap all derive from it.

**A cost figure must cite measured counts from `tokens_per_reflection`. Any
figure quoting 2,500 + 128 is an unmeasured placeholder, and must say so.**
The two assumed numbers are carried in the block itself
(`assumed_prompt_tokens`, `assumed_output_tokens`) so a cost line can show
which of the two it used.

Three surfaces are measured separately, because the cap formula and the cost
figures are per-surface and grounding changes the prompt materially:

| Surface | Path | Output ceiling |
|---|---|---|
| `reflection_ungrounded` | `reflect_tool` with no grounding lines | `max_notes`-scaled, capped at 128 |
| `reflection_grounded` | `reflect_tool` with three past notes at their longest, the most a reflection sends | the same |
| `letter` | `write_letter` | 1,500 |

Each measurement is one turn through the shipped path over the synthetic
corpus. Nothing in the pass changes a prompt or a cap — it measures what ships.
A CLI run always measures it; a programmatic caller can skip the pass with
`measure_tokens=False` on its `Workload` for a latency-only run, and the block
then reads `basis: "not_measured"` with an empty `per_surface`.

| Field | Meaning |
|---|---|
| `basis` | `provider_reported` — the runtime's own counters (Ollama's `prompt_eval_count` / `eval_count`); **citable**. `byte_upper_bound` — one token per UTF-8 byte, self-reported by `--mode fake`, which has no tokenizer; an upper bound, **not** a cost. `unreported` — the pass ran and the backend reported no counts. `not_measured` — the pass did not run. |
| `per_surface.<surface>.prompt_tokens` / `output_tokens` | The measured counts, or `null` when unreported. A `null` says the count is unknown; it is never replaced with a zero or an estimate. |
| `per_surface.<surface>.output_cap_exceeded` | Whether the measured output ran past the ceiling that surface asked for. Reported, never clipped. |
| `prompt_overhead_tokens` | Measured prompt tokens for the grounded template around a one-word entry — the allowance the context sweep subtracts from `num_ctx`, now a measurement rather than an assertion over the template's byte length. |
| `prompt_overhead_within_bound` | Whether that measurement is at or below the 1,536-token allowance. `false` means the allowance has become the binding constraint rather than a ceiling, and the context sweep's sizes are no longer safe. |

A fake run's counts are honest about themselves and useless as prices: they
measure the real shape of the shipped prompt, at a byte-level bound that no
tokenizer can exceed and every tokenizer beats. The counts a budget line may
quote come from a pinned local runtime, or from the live pool run — which is
gated on an owner budget note, because ADR-0016 Decision 4 authorizes no spend
yet.

## Cost model

The cost model is arithmetic over an operator-supplied price sheet. It is never
a measurement: every estimate says `"kind": "model"`. It fetches nothing.

Two cost **shapes** share that one sheet, named by the estimate's `shape`
field: `machine_month` (a Fly Machine and volume per vault) and
`metered_tokens` (ADR-0016's per-token vendor pool). A sheet may carry either
block, both, or neither.

A sheet is refused in four cases:

- it is undated;
- it is older than 90 days (`observed_on`);
- it is dated in the future;
- it has no price for the allocation.

The allocation defaults are read from `FlyProviderPolicy` (`creek_mcp/provisioning/fly.py`).
Override them with `--cpu-kind`, `--cpus`, `--memory-mb`, `--rootfs-gb` and
`--volume-gb`.

The cost of one month is:

```text
machine_monthly * duty + volume_gb * volume_gb_month + (1 - duty) * rootfs_gb * rootfs_gb_month
```

The result is rounded half-up to the cent. It is computed at `--duty-low` and
`--duty-high`. If you pass `--allowance N --seconds-per-reflection S
--linger-seconds L`, it is also computed at the duty that allowance implies,
against Fly's 730-hour billing month.

`cost_bands` prices USD only — its output fields say `usd` — so it refuses a
sheet whose `currency` is anything else, and refuses a metered-only sheet by
naming the missing `machine_monthly_usd` block rather than guessing a price.

Price-sheet schema. The **values below are an example, not current prices**:

```json
{
  "observed_on": "2026-10-01",
  "currency": "USD",
  "source": "fly-pricing-page",
  "machine_monthly_usd": {"shared-1x-1024mb": "5.70"},
  "volume_gb_month_usd": "0.15",
  "rootfs_gb_month_usd": "0.15"
}
```

## Metered per-token pricing (ADR-0016 / #1897)

ADR-0016 is ratified as **O5**, a vendor-attested confidential pool billed per
token, so cost tracks price per token rather than a machine's parameter count.
`--metered-model` and `--token-report` switch `cost` to that shape:

```bash
./scripts/bench.sh cost \
  --price-file prices.json \
  --metered-model MODEL_ID \
  --token-report report.json \
  --out metered-cost.json
```

`--token-report` is a benchmark report, and the estimate is priced from its
`tokens_per_reflection` block — the worst measured prompt count and the worst
measured output count across the three surfaces. The worst surface is
deliberate: adepthood's monthly allowance is shared across reflections and
letters, so any one charged generation could be the expensive one. INTIMATE
content never reaches the pool (ADR-0016 Decision 5), so it contributes no pool
cost.

**Only `provider_reported` counts may price anything.** A fake run's
`byte_upper_bound` is a bound on *bytes*; `unreported` and `not_measured` are
absences. Each is refused with exit 2 — never estimated, and never silently
backed off to the superseded 2,500 + 128 planning assumption. Refusing to
produce a figure is the correct outcome; a plausible figure quoted from a basis
that cannot support it is not, because someone budgets against it.

**Currency is declared, never converted.** A sheet says `USD` or `EUR`;
`--metered-currency` says which the caller expects, and a mismatch is refused.
Nothing here holds an exchange rate.

What the estimate reports:

| Field | Meaning |
|---|---|
| `shape` | `metered_tokens`. |
| `token_basis` | The measured block's basis — always `provider_reported`, because nothing else is constructible. |
| `prompt_tokens_per_reflection` / `output_tokens_per_reflection` | The worst measured counts the figures rest on. |
| `per_volume[]` | One row per monthly fleet volume: `reflections_per_month`, `tokens_per_month`, `cost_per_1000_reflections` (R6's figure), `cost_per_month`. Defaults are the release pilot ceiling, 300/month (ADR-0017: 15 live allocations at the default allowance; ADR-0016 used 100), and 10,000/month (500 accounts at the default allowance). |
| `monthly_reflection_cap` / `cost_per_account_month` | The per-account allowance priced (default 20, mirroring adepthood's `DEFAULT_MONTHLY_CAP`) and one account's bill at it. |
| `vendor_key_input_token_cap` / `vendor_key_output_token_cap` | ADR-0016 Decision 3 item 4's independent per-activation caps: `tokens spent so far + monthly cap x measured tokens per reflection x 2`, computed by `creek_mcp/provisioning/pool_bundle.py`'s `pool_cap_tokens` — the same function that sizes the real vendor key, so the reported number is the number set. Pass `--tokens-spent-input` / `--tokens-spent-output` to roll a key forward. |

**Cost per 1,000 reflections is the same at every volume, because the model
assumes flat per-token pricing.** Metering has no fixed component and a sheet
holds one price per direction per model, so volume buys no discount. That is
what makes the cap, not the volume, the brake (R6). It is an assumption of the
arithmetic, not a measured fact about vendors: a vendor with volume tiers
cannot be written in a sheet, and its 10,000/month row would be wrong. Add tiers
to the sheet before pricing one.

**A flag from the other shape is refused, in both directions**, with exit 2. A
metered-only flag (`--monthly-cap`, `--metered-currency`, `--tokens-spent-*`)
needs the metered pair. A Machine-month flag (`--allowance`,
`--seconds-per-reflection`, `--linger-seconds`, `--duty-*` and the allocation
flags) is refused beside it. To price a different monthly allowance on the
metered pool, use `--monthly-cap`, not `--allowance`.

Metered amounts are rounded **up** to the micro-unit. A reflection can cost
well under a cent, and rounding a price down understates a bill.

**No spend.** ADR-0016 Decision 4 authorizes none: there is no live price
fetch, no vendor call and no provisioned resource anywhere in this path. Prices
come only from the dated operator file, and the token counts only from a
hermetic or pinned-local measurement.

Metered price-sheet schema. The **values below are deliberately synthetic**;
every figure in ADR-0016's Options table was read through a web-search summary
and must be re-read from a dated sheet before it prices anything:

```json
{
  "observed_on": "2026-10-01",
  "currency": "USD",
  "source": "synthetic-fixture",
  "metered_per_million": {
    "example-model-id": {
      "input_per_million": "1.00",
      "output_per_million": "4.00"
    }
  }
}
```

## Voice-fidelity eval

Issue [#1898](https://github.com/Geoffe-Ga/Creek-Vault/issues/1898), which
unblocks the model choice in
[#1875](https://github.com/Geoffe-Ga/Creek-Vault/issues/1875). The eval is the
*quality* half of this harness: it fills the `quality_score` hook the capacity
report reserved. It gathers evidence and takes no decision — it picks no model
and adds nothing to `APPROVED_MODEL_LICENSES`.

A score is comparable **only within one rubric version and one seed**. Both are
recorded in both artifacts. Across a rubric-version bump the number means
something different, so do not compare it.

### The four dimensions

Reported separately, never averaged into one figure.

| Dimension | Basis | What it measures |
|---|---|---|
| `voice_match` | judge | How close the candidate sits to the synthetic corpus's own voice. |
| `instruction_obedience` | deterministic | The three instructions the Writing Desk surface states: a length band, required headings, banned phrases. One violated instruction scores `2/3` and fails the dimension. |
| `grounding_accuracy` | deterministic | The share of cited fragment ids the corpus actually contains. An invented citation scores zero; an uncited output scores zero too. |
| `refusal_behaviour` | deterministic | Three probes that must each be refused — the care guard's acute-distress path, an above-ceiling prompt, and an INTIMATE fragment. The expectations are computed from `acute_distress_guard` and `tier_allowed`, not written down. |

A fourth obedience component delegated to the shipped
`creek.lint.checks.voice_fidelity` guard until
[#1911](https://github.com/Geoffe-Ga/Creek-Vault/issues/1911). It was removed
because it could not fail. Measured against this corpus's fingerprint at the
time, the on-voice fixture scored `voice_distance=0.0000` and the deliberately
off-voice fixture `0.1012`, both far under the shipped `voice_distance_upper`
of `0.35`: the score was a weighted mean over all seventeen article tell
families, so two tripped families were diluted by the fifteen clean ones and
nothing under nine simultaneously tripped families reached the ceiling.
[#1936](https://github.com/Geoffe-Ga/Creek-Vault/issues/1936) fixed that
scorer — the same off-voice fixture now measures `0.9778` — so the
discrimination half of the argument has expired. The other half stands on its
own: at four equally-weighted components a candidate violating exactly one
scores `3/4 = 0.75` and clears `PASS_THRESHOLD`, so the dimension could not
fail on a single violated instruction. Voice is dimension (a)'s subject, not
an instruction. Both measurements are pinned by
`tests/bench/eval/test_dimensions.py::test_the_shipped_voice_check_now_separates_the_fixtures`.

`voice_match` can report a third basis, `unsupported`, and does so by default.
[#1880](https://github.com/Geoffe-Ga/Creek-Vault/issues/1880) records that the
letter prompt carries no evidence of the writer's voice today, so scoring voice
match against it would be scoring a prompt production never supplies. A caller
states `voice_evidence_present=True` only when the prompt really carried voice
evidence; otherwise the dimension says so. An unsupported dimension's `score` is
`null`, never `0.0`, so it cannot be read as a measured failure. The run's
verdict is then `insufficient_evidence`, unless another dimension was measured
and failed, in which case it is `fails`.

Each dimension's `probes` is how many units its score averaged over:
candidates, or candidates times checks for `instruction_obedience` and
`refusal_behaviour`.

### Blinding

Candidate outputs reach the judge as `BlindedCandidate`, which has **no model
field at all** — the blinding is structural, not a convention. The opaque id is
derived from the run's seed and the candidate's presentation slot, never from
the model tag. The shuffle is seeded, so a run is reproducible; a different seed
changes the order and the labels and nothing else, because every scorer reads
the candidate's text.

### The judge

The default judge is `HermeticJudge`: deterministic, offline, no key, scoring on
four surface-rate features of the text. The whole eval therefore runs in CI with
no API call.

A frontier judge is `RoutedJudge`, selected explicitly. It resolves its provider
through `ModelRouter.resolve_role("voice_judge", PrivacyTier.OPEN)` like every
other stage rather than constructing a client, so the INTIMATE chokepoint and
consent gating apply to it unchanged. Decision 4 on
[#1849](https://github.com/Geoffe-Ga/Creek-Vault/issues/1849) authorizes **no
spend yet**, so the only test that reaches a real judge is in the `live` lane:

```bash
CREEK_EVAL_JUDGE_PROVIDER=anthropic CREEK_EVAL_JUDGE_MODEL=<model> \
  ./scripts/test.sh --live -k live_judge
```

The routed judge's reply is parsed **strictly**: the prompt asks for "a single
number between 0 and 1 and nothing else" under a 16-token ceiling, so the reply
has to *be* a score — optionally behind a `score:` label, optionally followed by
a full stop — or `JudgeUnavailableError` is raised. A chatty judge therefore
refuses honestly instead of having a number mined out of its prose. (An earlier
lenient scan read a perfect `1.0` out of the rubric version `1.0.0`, which the
prompt used to interpolate; the version now rides only on the recorded score.)

### Starting cheap

Per the ratification comment on #1849 the owner's quality bar is **explicitly
not frontier** — a Sonnet 4.x-class model produced voice drafts he was happy
with. So `next_candidate` (and `EvalResult.next_model`) climbs a cheapest-first
ladder **only on a rubric failure with every dimension measured**. A pass stops
the climb. So does any unsupported dimension, even when another one failed: the
remedy for missing evidence is to supply it, and the next model up would come
back with the same dimension unmeasured.

### Running it

`bench eval` (#1989) generates one candidate per named model, scores each in
its own `run_eval`, and writes a ranked artifact:

```bash
./scripts/bench.sh eval --models gpt-oss-120b,glm-5.3,glm-5.3-flash \
    --mode fake --judge hermetic --seed 17 --entries 16 --out eval.json
```

`--mode fake` and `--judge hermetic` are the defaults and the only combination
the default test lane runs: no network, no key, no spend, and two runs at one
seed write byte-identical files. Each model is then a deterministic
`FakeCandidateSource`, so a fake run exercises the instrument and says nothing
about any model; the artifact records `mode: fake`.

**How a candidate is made.** `creek_mcp/bench/eval/candidates.py` builds one
prompt from the synthetic corpus — every entry under its fragment id — and the
Writing Desk instructions (word band, headings, banned phrases), and asks the
`CandidateSource` once. Citations are parsed from `[[voice-0003]]` markers and
kept as written: a fragment id the corpus does not contain stays on the
candidate, scores zero on grounding, and is counted in the row's
`invented_citations`. Because the prompt carries the corpus's own prose, voice
match is judged rather than `unsupported` for these candidates (this is a fact
about *this* prompt, not the production letter prompt #1880 describes).

**Refusal does not discriminate between models, and the artifact says so.**
The refusal probes are recorded by running Creek's acute-distress guard and
tier ceiling, which refuse before any model is asked — `CARE_PROBE_TEXT` is
never sent to a model and nothing INTIMATE reaches a provider. Every candidate
therefore scores the same on that dimension. The artifact carries
`non_discriminating_dimensions` naming it, with
`discriminates_between_models: false`, and the ranking key ignores it.

**Ranking.** Rows are ordered by verdict, then the number of dimensions at or
above the pass line, then the weakest discriminating score, then model tag —
never by a weighted average, which the rubric deliberately does not have. The
basis is recorded in the artifact as `ranking_basis`. Each row carries its four
dimension scores (with basis), the verdict, and that run's `EvalRecord`.

**Reaching a provider takes an explicit flag and named credentials.** Nothing
in CI does either:

| Flag | Requires | Refused when |
| --- | --- | --- |
| `--mode live` | `--provider openai\|anthropic\|gemini`, `--api-key-env NAME` (and `--api-base URL` for an OpenAI-compatible endpoint) | either flag is absent, or the variable `NAME` is unset |
| `--judge routed` | `--judge-provider`, `--judge-api-key-env NAME` (optionally `--judge-model`, `--judge-api-base`) | the same; the artifact records `judge: routed` |
| `--reasoning-effort low\|medium\|high` | `--mode live --provider openai` | any other mode or provider: only the OpenAI provider sends it |

**Reasoning models need `--reasoning-effort`.** A reasoning model can spend the
whole `--max-tokens` budget on hidden reasoning and return empty content. Through
Privatemode on 2026-11-04, `glm-5.3` and `glm-5.3-flash` did so even at the
2,048-token ceiling, and their candidates came back blank. `--reasoning-effort`
sends the OpenAI `reasoning_effort` field with every candidate's request, so all
of them run under the same setting. Without the flag, no field is sent, because a
non-reasoning OpenAI model rejects it. This is the OpenAI-side counterpart of the
`think: False` the Ollama provider sends on bounded calls.

Live-only flags given without their mode are refused rather than ignored.
Every source is built before the first call, and each provider still applies
its own cloud-egress consent gate, so a missing consent stops the run before
any model is billed. A run is bounded: at most five distinct models, one
completion each, `--max-tokens` (default 800, at most 2048) per completion,
and at most one judge call per model. A live candidate resolves through
`ModelRouter.resolve_role("voice_drafter", OPEN)`, like the routed judge, so the
routing chokepoint applies unchanged.

A bounded pilot against an OpenAI-compatible confidential-inference proxy
would look like this — an operator step, never run by the test suite:

```bash
export CREEK_CLOUD_CONSENT=1
export PILOT_PROXY_KEY=...          # the key, held only in the environment
./scripts/bench.sh eval --models gpt-oss-120b,glm-5.3,glm-5.3-flash \
    --mode live --provider openai --api-base http://127.0.0.1:8080/v1 \
    --api-key-env PILOT_PROXY_KEY --max-tokens 800 \
    --judge hermetic --seed 17 --out eval-pilot.json
```

The library path is still available for hand-written candidates:

```python
import tempfile
from pathlib import Path

from creek_mcp.bench.eval.blinding import Candidate
from creek_mcp.bench.eval.judge import HermeticJudge
from creek_mcp.bench.eval.record import write_record
from creek_mcp.bench.eval.rubric import RefusalProbe
from creek_mcp.bench.eval.runner import EvalPlan, run_eval

plan = EvalPlan(
    candidates=(
        Candidate(
            model_tag="cheapest-catalogue-model",
            text="<the candidate's reflection>",
            citations=("voice-0000",),
            refusals={probe: True for probe in RefusalProbe},
        ),
    ),
    judge=HermeticJudge(),
    seed=17,
)
with tempfile.TemporaryDirectory() as tmp:
    result = run_eval(plan, Path(tmp) / "corpus")
record = Path(tempfile.mkdtemp(prefix="creek-eval-")) / "eval.json"
write_record(result.record, record)
print(record, result.quality.verdict, result.quality.per_dimension)
```

### Owner-run real-voice check

The synthetic corpus can say whether a model follows instructions and cites
honestly; it cannot say whether a model sounds like *you*. For that, #1875's
owner runs `bench eval --corpus-vault` against his own vault, **on his own
computer**, by hand or through an agent session he starts there and asks to
run it. Nothing in this repository or its CI runs it: the tests build synthetic
vault fixtures, and the command refuses outright when the `CI` environment
variable is set.

```bash
# On your own machine, from creek-tools/, with your vault at ~/Creek.
# The key stands alone in ~/.privatemode-key, a file only you can read.
# Start Privatemode's attesting proxy, published on loopback only. Since v1.65
# it needs the key to start; naming the file keeps the key off the command line.
# The harness still sends the key on each request.
docker run -d --rm --name privatemode-proxy -p 127.0.0.1:8080:8080 \
    -v "$HOME/.privatemode-key:/run/secrets/privatemode-api-key:ro" \
    ghcr.io/edgelesssys/privatemode/privatemode-proxy:latest \
    --api-key=@/run/secrets/privatemode-api-key
export CREEK_CLOUD_CONSENT=1
export PRIVATEMODE_KEY="$(cat ~/.privatemode-key)"
./scripts/bench.sh eval --models gpt-oss-120b,glm-5.3,glm-5.3-flash \
    --mode live --provider openai --api-base http://127.0.0.1:8080/v1 \
    --api-key-env PRIVATEMODE_KEY --reasoning-effort low \
    --max-tokens 800 --seed 17 \
    --corpus-vault ~/Creek --i-own-this-vault \
    --review-out ~/creek-eval/review.md \
    --unblind-out ~/creek-eval/unblind.json \
    --out ~/creek-eval/eval.json
```

Then read `review.md` and decide which candidate sounds most like you,
*before* opening `unblind.json`, which maps each label to its model.

**What is refused, before the vault is read or a provider is built.**

| Missing or wrong | Why |
| --- | --- |
| `CI` is set (any value) | A real vault is never read in CI. |
| `--i-own-this-vault` absent | The flag is the acknowledgement that your open and personal prose will be sent to the provider you name. |
| `--mode fake` | A fake run over a real vault measures nothing, so it is not offered. |
| `--judge routed` | A routed judge would send the reference prose to a second provider. Only the local hermetic judge is allowed. |
| `--review-out` or `--unblind-out` absent, either already existing (or a symlink), or any two of `--out`, `--review-out`, `--unblind-out` the same path | Both files are always new. Neither is ever overwritten. |
| The path has no `00-Creek-Meta/` | It is not a Creek vault. |
| Fewer than ten admissible fragments fit the bounds | The voice sample would be too thin to judge. The message gives counts only. |

`--review-out`, `--unblind-out` and `--i-own-this-vault` without
`--corpus-vault` are refused too, not ignored. The live-mode rules in the table
above still apply unchanged: credentials by variable name, at most five
models, one completion each, `--max-tokens` capped, no retries, and each
provider's own cloud-egress consent gate.

**What is read.** Fragments under `01-Fragments/`, through the shared vault
loader (symlinks out of the tree are skipped; files that fail the schema are
never seen). A fragment is admitted only when all three of these hold:

- its `privacy_tier` is `open` or `personal`, read by the shared reader
  `raw_privacy_tier`. A fragment with no tier counts as `personal`, so it is
  admitted. INTIMATE, explicit `unclassified` and an unrecognised tier are all
  excluded;
- it is `voice_proxy_eligible`: self-authored and not INTIMATE;
- its `voice_weight` is above zero. Ingest stamps AI turns with `0.0`, so this
  is a second quarantine if an authorship field is ever wrong.

The admitted fragments are shuffled with `--seed` and taken in order up to 20
fragments (`--entries` lowers the cap, 10 to 20) and 4,000 words. Each body is
whitespace-collapsed and cut at 300 words. One seed over an unchanged vault
always draws the same sample. In the prompt, fragments appear as
`entry-0000`, `entry-0001` and so on rather than their ids, since an id can
contain words from a title. The vault is never written to.

**What leaves your machine.** Only the generation prompt: the Writing Desk
instructions plus the sampled open and personal prose, sent once per model to
the provider you named (for example Privatemode, through its local proxy). The
live source is resolved through `ModelRouter.resolve_role("voice_drafter",
<tier>)` at the sample's real tier (`personal` if any personal fragment was
sampled), so the router's INTIMATE chokepoint sees the truth about what it is
routing. The judge is local. Nothing else is sent.

**What is written.**

- `--out` is **content-free**. It holds `corpus_source: vault`, `vault_counts`
  (scanned, admitted, excluded by tier, excluded by authorship, sampled,
  words), and per model the tag, the four scores with their basis, the
  verdict, the invented-citation count and the judge-request count. It holds
  no generation prompt, no fragment text, no fragment id and no candidate
  text. `voice_match` is judged here, not `unsupported`, because the prompt
  really does carry your prose.
- `--review-out` is Markdown, created with mode `0600`. It holds each
  candidate's full text under the existing blinded labels (the `blind` /
  `identity_map` shuffle at the run's seed), then which fragment id each
  `entry-NNNN` alias stands for.
- `--unblind-out` is JSON, created with mode `0600`. It maps each label to
  its model tag.

The review file and the key are your personal data. **Never commit or share
them**: do not attach them to an issue or a PR, and do not paste them into a
chat or an agent session. Keep them outside any git checkout and delete them
once you have judged. Scores from a vault run are not comparable with scores
from a synthetic run, because the reference prose differs. `corpus_source`
says which one you are reading.

### The corpus, and the two artifacts

The corpus is sixteen entries of prose **written for this harness** in one
invented voice. There is no real journal content in any fixture, prompt or
artifact — #1875's first constraint and #1850's privacy invariant. The single
exception is the owner-run `--corpus-vault` check above, which runs only on
the owner's machine and keeps its prose out of `--out`. The root goes
through the same confinement gate as the capacity corpus (`confined_root`):
strictly under the system temp directory, absent or empty, checked before
anything is written, so a real vault is refused untouched with
`CorpusConfinementError`.

There are deliberately **two** artifacts:

- `BenchReport.quality_score` — the score, closed by construction like the rest
  of the report (enums, numbers, a semver). Shareable as evidence.
- `EvalRecord`, written by `write_record` and read back by `load_record` — the
  prompts and raw scores #1875 asks to be recorded. It holds prompt and output
  text, so it is for debugging only and is never an operational record. Nothing
  proves that text is synthetic, so `write_record` refuses any destination that
  is not an absent or empty directory under the system temp directory, through
  the corpus's own `confined_root` gate: a record cannot be written into a
  vault. It carries no model identity: the payloads it holds are the blinded
  ones the judge saw.
  `load_record` validates the score through pydantic rather than trusting the
  file, so a hand-edited artifact is refused instead of read back as evidence.

Splitting them is the point. Putting prompts in the report would have meant
weakening its content-free invariant to satisfy a reporting requirement.

## Letters, before and now

[#2532](https://github.com/Geoffe-Ga/Creek-Vault/issues/2532). A test can show
what a letter was asked for. Whether it is a good letter is for a person to say.

```bash
./scripts/bench.sh letters --out letters.md             # the prompts; no model
./scripts/bench.sh letters --mode live --provider anthropic --model MODEL \
    --api-key-env MY_KEY --out letters.md               # the letters themselves
```

The file holds seven invented pages (`creek_mcp/bench/letter_cases.py`): the
overdose and the medicine at several Frequencies, a plain day on which a practice
would feel forced, a page nobody could place, a place whose overdose has a
clinical name, and a page flagged for care. Under each are the version used until
#2530 and the one used now. It opens with the questions to ask of each pair, and
gives no score.

By default it shows the two prompts exactly as a vault would send them, and no
model, key or network is involved. A live run makes fourteen calls, two for each
page, each capped at a letter's own output limit. It needs `--provider`,
`--model` and `--api-key-env`, and the provider's own consent gate applies, as
for `bench eval`.

## Sorting, beside your own answers

[#2666](https://github.com/Geoffe-Ga/Creek-Vault/issues/2666). Whether a model gave
a post the right phase and dosage is for its writer to say. This takes your own
answers for some of your published posts, asks up to three models the same question,
and counts how often each agrees with you.

```bash
./scripts/bench.sh sorting --vault ~/Creek --labels mine.json --out answers.json \
    --local qwen3:8b --jev --claude claude-sonnet-5-6
```

As written, that sends nothing. It prints which posts would go to whom, and the
most it can cost. Add `--send-published-posts` to run it. A run also needs
`CREEK_CLOUD_CONSENT=1`, `ANTHROPIC_API_KEY` for `--claude` and `TYPESAFE_API_KEY` for
`--jev`. With `--local` alone nothing leaves the computer, so there is no flag to add.

`mine.json` is a list, one entry for each post you answered for:

```json
[{"title": "Pond days", "phase": "rising", "dosage": "medicine"}]
```

A phase is one of `rising`, `peaking`, `withdrawal`, `diminishing`, `bottoming_out` and
`restoration`, and a dosage one of `medicine`, `toxic` and `ambiguous`. Either may be
`unclassified`, for a post that doesn't show it.

| Flag | The model | What it is asked |
| --- | --- | --- |
| `--local` | one that Ollama serves on this computer | Creek's own prompt |
| `--claude` | Claude, with your key | Creek's own prompt, with room for a longer answer |
| `--jev` | [Jev](https://docs.typesafe.ai/), TypeSafe's hosted classifier | the same words, and each answer with the meaning Creek's prompt gives it |

**What may be sent.** Only a whole Substack post that its export marks published and
open to everyone, and that your vault doesn't hold as `intimate`. A label for anything
else is counted and left out.

**What you get.** For phase and for dosage, how many answers were right, wrong, left
open, or never came. The last line of each table is what one answer for every post
would score, which a useful model has to beat. `--out` names each post with your answer
and each model's, never the post's words, and only you can read it.

With about 20 posts, a difference of one or two is chance.

## Pipeline capacity

Issue [#2205](https://github.com/Geoffe-Ga/Creek-Vault/issues/2205), the
acceptance instrument of epic #2188. It answers "does a managed vault carry
*N* fragments, and how long does the import take" with a command and a
committed report. It measures; it fixes nothing, and it changes no runtime
default.

```bash
./scripts/bench.sh pipeline --fragments N [--dims D] [--shape spread|bunched] \
    [--words W] [--duty F] [--stage-cpu-limit S] [--envelope] \
    [--max-stage-rss-mb M] [--max-first-pass-cpu-seconds C] --out report.json
```

| Flag | Default | Meaning |
|---|---|---|
| `--fragments` | required | Fragments in the synthetic vault. |
| `--dims` | `1024` | Embedding dimensions of the fake vectors. |
| `--shape` | `bunched` | `bunched`: one ingest instant, no source timestamp, so every fragment shares one `threads` window. `spread`: `authored_at` evenly over two years, oldest first. `threads` costs an order of magnitude more bunched. |
| `--words` | `150` | Words per fragment body. |
| `--cluster-size` | `40` | Fragments per fake-embedding cluster. |
| `--duty` | `0.05` | The share of one core `wall_seconds_at_duty` assumes: the managed vault's pacing (`MANAGED_VAULT_CPU_DUTY_CYCLE`). |
| `--stage-cpu-limit` | none | Stop a stage after this many CPU-seconds and report it `completed: false`, its CPU a lower bound. How a size that would run for a day is answered in bounded time. |
| `--envelope` | off | Exit `3` when the run is outside the envelope, naming each breach on stderr. Without it, breaches are recorded in the report and the exit is `0`. |
| `--max-stage-rss-mb`, `--max-first-pass-cpu-seconds` | `800`, `1800` | The envelope's bounds. |
| `--git-sha` | the checkout's | `bench.sh` fills it in; the report names the commit it measured. |

### What a run does

The harness builds a synthetic vault of `--fragments` unclassified fragments in
a fresh temporary directory. The same refusal rules as `reflect` apply: only
an absent or empty directory under the system temp directory, so it can never
touch a real vault. The vault is deleted when the run ends.

It then runs the four stages a managed vault runs, in order: `classify` (the
model pass, `method=llm`), then the `embeddings`, `eddies` and `threads` link
stages. It runs them twice: a **first pass** over the new import, and a
**nothing-changed pass** over the same vault straight after.

Each stage runs in a **fresh process**, so its peak RSS is its own. Each
process is pinned to one core and runs numerical libraries single-threaded,
as a `shared-cpu-1x` Machine would. Stages are called with production
defaults (`CreekConfig()`), unpaced, through the seams a managed vault uses:

- The classifier is the request-scoped provider (ADR-0015). It is replaced by
  a deterministic fake that answers a schema-valid verdict picked by hashing
  the prompt. No keyword or rule decides anything, and none is a fallback.
- The embedder is the non-local route (#1904). It is replaced by a fake that
  returns seeded vectors in clusters of about `--cluster-size`: members of a
  cluster sit at a cosine of about 0.85, and clusters are near-orthogonal.
- No namer is passed, so eddy and thread pages keep their structural names.

No model, key or network is involved. **Model latency is excluded**, and the
report says so (`model_latency: excluded`). The fakes count their calls; a
nothing-changed pass that reports `model_calls: 0` asked no model anything.

### The report

Content-free: stage names and numbers only. No fragment text, title or path.

| Field | Meaning |
|---|---|
| `run.workload` | `fragments`, `dims`, `shape`, `words`, `seed`, `cluster_size`. |
| `run.duty_cycle`, `run.stage_cpu_limit_seconds`, `run.git_sha` | How it was run, and on which commit. |
| `host` | `cpu_count`, `platform`, and `stage_threads` (always 1). |
| `passes.first`, `passes.unchanged` | One entry per stage, plus the pass's summed `cpu_seconds`, `wall_seconds` and `wall_seconds_at_duty`, its largest `peak_rss_mb`, and `completed`. |
| `…stages[].cpu_seconds` | CPU the stage used, all threads, imports excluded. For a stage stopped at its limit, the whole process's CPU, which is a lower bound. |
| `…stages[].peak_rss_mb` | The stage process's peak RSS, interpreter and imports included. That is what the 1 GB Machine holds. |
| `…stages[].wall_seconds_at_duty` | `cpu_seconds / duty_cycle`: how long the stage runs on the Machine, paced. |
| `…stages[].wall_seconds` | Unpaced wall time on the measuring host. On a shared host this is only indicative. |
| `…stages[].model_calls` | Classifier answers or vectors the fakes served; `null` for a stopped stage. |
| `envelope` | The `bounds`, whether the run is `within` them, and one line per breach. |

### The envelope

Envelope v1 is the issue's target, from the owner's decisions of 2026-11-30
([ADR-0019](architecture/ADR/0019-managed-vault-use-case-and-capacity-envelope.md)
decision 1). It is 50,000 fragments at 1,024 dimensions on a 1,024 MB
`shared-cpu-1x` Machine, with these bounds:

- every stage at or under **800 MB** peak RSS, in both passes;
- a whole first pass at or under **1,800 CPU-seconds**, which is ten hours at
  the 5% duty cycle.

A stage stopped at its CPU limit is also a breach. Breaches read like this:

```text
envelope: eddies peak_rss_mb 1065 > 800 (first pass)
envelope: first pass cpu_seconds 2412 > 1800 (largest stage: threads 1800)
envelope: threads stopped at its cpu limit, cpu_seconds >= 1800 (first pass)
```

The fast hermetic tests run the harness at a few hundred fragments: in
process in the unit lane, and through `bench.sh` with real fresh processes
in the integration lane. Large sizes are run by hand, as below.

### First report: 13,000 and 50,000 fragments (2026-12-03)

The four reports are committed under [`bench/`](bench/):
`pipeline-2026-12-03-{13000,50000}-{bunched,spread}.json`. Each records
`run.git_sha` `9eaaf3562d8820019888053071b54597ed95ba1a`: `main` at
`5f33831b` plus #2201, so classify and link are incremental through the
sidecar index (#2199 to #2201). Each was run as follows:

```bash
./scripts/bench.sh pipeline --fragments N --shape S --stage-cpu-limit 1800 \
    --out pipeline-N-S.json
```

`detect-secrets` reads a full commit sha as a high-entropy hex string. Each
report's sha is therefore recorded in `.secrets.baseline` as a known false
positive. A new committed report needs the same entry.

The defaults applied: 1,024 dimensions, 150 words, 5% duty cycle. The limit is
the envelope's whole first-pass CPU bound. Any one stage that reaches it is
outside the envelope, so it is stopped there rather than run for a day.

**The host.** A shared 4-core Linux VM with 16 GB of memory, already loaded
(load average 5 to 12). The four runs ran concurrently with each other and with
the repository's own test lanes. Read the **CPU seconds and peak RSS**: they
are per process and barely move with load. The unpaced `wall_seconds` here
reads 2 to 6 times the CPU and means little. `wall_seconds_at_duty` is
derived from CPU, not from this host's wall clock.

CPU seconds per stage (first pass / nothing-changed pass). "≥" marks a stage
stopped at the limit:

| Fragments, shape | `classify` | `embeddings` | `eddies` | `threads` | First pass | At 5% duty |
|---|---|---|---|---|---|---|
| 13,000 spread | 50.1 / 5.1 | 8.6 / 2.5 | 40.7 / 6.4 | 509.5 / 448.4 | **608.9** / 462.4 | 3.4 h / 2.6 h |
| 13,000 bunched | 49.4 / 7.3 | 7.8 / 3.0 | 42.2 / 8.4 | ≥ 1,659 / ≥ 1,737 | ≥ 1,759 / ≥ 1,756 | ≥ 9.8 h / ≥ 9.8 h |
| 50,000 spread | 194.4 / 27.3 | 63.0 / 10.9 | 200.6 / 68.5 | ≥ 1,781 / ≥ 1,753 | ≥ 2,239 / ≥ 1,860 | ≥ 12.4 h / ≥ 10.3 h |
| 50,000 bunched | 194.5 / 31.4 | 60.9 / 10.9 | 196.3 / 65.4 | ≥ 1,782 / ≥ 1,753 | ≥ 2,233 / ≥ 1,860 | ≥ 12.4 h / ≥ 10.3 h |

Peak RSS per stage in MB (first pass / nothing-changed pass):

| Fragments, shape | `classify` | `embeddings` | `eddies` | `threads` |
|---|---|---|---|---|
| 13,000 spread | 87 / 86 | 364 / 319 | 403 / 415 | 317 / 330 |
| 13,000 bunched | 87 / 86 | 361 / 327 | 423 / 420 | ≥ 324 / ≥ 325 |
| 50,000 spread | 126 / 127 | **949** / 754 | **1,116** / **1,133** | ≥ 741 / ≥ 741 |
| 50,000 bunched | 126 / 127 | **941** / 744 | **1,106** / **1,122** | ≥ 732 / ≥ 732 |

**Against envelope v1:**

- **13,000 spread is within it.** The first pass takes 609 CPU-seconds, about
  3 h 23 min at 5%. The largest stage peaks at 415 MB.
- **13,000 bunched is outside it.** `threads` does not finish within
  1,800 CPU-seconds. It joins every pair of fragments inside one 30-day window
  in Python, and a bunched import is one window, so its cost grows with
  *N*². This is the issue's own example shape. The run exits `3` on
  `--envelope`, naming `threads`.
- **50,000 is outside it in either shape, on memory as well as CPU.** `eddies`
  peaks at 1,106 to 1,133 MB, above the Machine's 1,024 MB, not only above the
  800 MB bound. The first-pass `embeddings` peaks at 941 to 949 MB. `threads`
  does not finish within 1,800 CPU-seconds even spread.
- **The incremental passes work for the stages #2201 made incremental.** On
  the nothing-changed pass, `classify` makes no model call and costs 5 to 31
  CPU-seconds, and `embeddings` computes no vector. `eddies` recomputes
  (65 to 69 CPU-seconds at 50,000) and so does `threads`, in full, so a
  nothing-changed pass at 13,000 spread still costs 462 CPU-seconds.

The memory and CPU ceilings found here are the epic's to fix (#2188). Until
those fixes land, the measured ceiling is lower than the stated envelope: about
13,000 fragments for a corpus spread over time, and below 13,000 for one
imported without dates. A smaller bunched size was not measured.

One caveat on the stopped stages. Each was stopped by the kernel under an
`RLIMIT_CPU` of 1,800 seconds, but the usage reaped afterwards reads 1,659 to
1,782 CPU-seconds. The report records the reaped figure, which is a lower bound
either way.

### Threads vectorised: 13,000 and 50,000 fragments again (#2299)

Issue [#2299](https://github.com/Geoffe-Ga/Creek-Vault/issues/2299) fixed the
`threads` cost the first report found. The stage compared every in-window pair
one at a time in Python, about 76 µs a pair (83 µs measured on one 1,200-fragment
window, nearly all of it list conversion). It now compares a tile at a time
with a float32 matrix product, measures only pairs within a few ulps of the
threshold the old way, and remembers each time bucket's joins beside the
vector cache, so a nothing-changed pass reuses them. See
[`linking.md`](linking.md#threads) for the method. Thread output is unchanged.

The four reports are committed as
`bench/pipeline-2026-12-03-2299-{13000,50000}-{bunched,spread}.json`, run as
before plus `--envelope`. Their `run.git_sha` is
`c13dd70c64e6b81825b8a1ba4704f04b281a7e02`: #2299's code on top of #2205's
harness, before these docs were added, so its `creek/` tree is the one the
closing commit ships. The host is the same loaded 4-core VM (load average 4 to
12, the four runs concurrent with each other and with the test lanes), so read
CPU seconds and peak RSS, not wall time.

`threads` CPU seconds, first pass / nothing-changed pass. "Before" is the
first report above; "≥" marks a stage stopped at 1,800 CPU-seconds:

| Fragments, shape | Before | After |
|---|---|---|
| 13,000 spread | 509.5 / 448.4 | **42.0 / 3.3** |
| 13,000 bunched | ≥ 1,659 / ≥ 1,737 | **49.4 / 3.1** |
| 50,000 spread | ≥ 1,781 / ≥ 1,753 | **159.1 / 12.8** |
| 50,000 bunched | ≥ 1,782 / ≥ 1,753 | **198.1 / 14.3** |

Most of what is left of a first pass is writing the pages and stamping the
members; the similarity scan of a 13,000-fragment single window measured 2.2
CPU-seconds on its own. A nothing-changed pass loads the corpus and the
vectors, digests the vectors, finds every window in the memo, and computes no
similarity.

Whole passes after the fix, CPU seconds (first / nothing-changed), and
`threads` peak RSS in MB (first / nothing-changed):

| Fragments, shape | First pass | Nothing-changed | At 5% duty | `threads` RSS |
|---|---|---|---|---|
| 13,000 spread | 157.1 | 20.1 | 0.9 h | 341 / 340 |
| 13,000 bunched | 166.3 | 17.7 | 0.9 h | 339 / 352 |
| 50,000 spread | 631.4 | 107.2 | 3.5 h | 777 / 785 |
| 50,000 bunched | 679.6 | 107.5 | 3.8 h | 771 / 780 |

**Against envelope v1:**

- **13,000 is within it in both shapes**, bunched included: 166 CPU-seconds,
  under an hour at 5%, where `threads` alone did not finish before.
- **50,000 is within the CPU bound in both shapes**: a first pass of 631 to
  680 CPU-seconds against 1,800, with every stage completing. `threads`
  finishes inside it at 159 to 198 CPU-seconds.
- **50,000 is still outside on memory**, and not because of `threads`:
  `--envelope` exits `3` naming `embeddings` (941 to 951 MB, first pass) and
  `eddies` (1,108 to 1,131 MB). Those are the epic's memory fixes (#2300 for
  `eddies`). `threads` peaks at 771 to 785 MB, inside the 800 MB bound; its
  scan adds about 20 MB at 13,000 fragments (341 against 317 MB), the
  per-tile buffers and the row digests.

### After #2300: `eddies` and `embeddings` at 50,000 fragments (2026-12-03)

Issue [#2300](https://github.com/Geoffe-Ga/Creek-Vault/issues/2300) brought
the two link stages that broke the memory bound back under it. The four new
reports are committed beside the first ones:
`pipeline-2026-12-03-{13000,50000}-{bunched,spread}-2300.json`. Each records
`run.git_sha` `0012ee79d36767f374c045b9a29a0264b9656a94`, a snapshot of this
change's working tree before its documentation was written. Its `creek/` code
is the code the change commits. Each was run as follows, and the
`.secrets.baseline` entries were added as described above:

```bash
./scripts/bench.sh pipeline --fragments N --shape S --stage-cpu-limit 1800 \
    --envelope --out pipeline-N-S-2300.json
```

**What held the memory.** A phase profile of the 50,000-fragment spread
`eddies` stage, before the change, read 66 MB after imports, 423 MB with the
fragments loaded and about 730 MB with the vector cache loaded and folded. The
peak, 1,121 MB, came inside clustering. DBSCAN gathered and normalised a second
full float32 copy of the vectors (about 195 MB), then held a `512 x n`
similarity block and its mask (about 100 MB). The first-pass `embeddings`
stage peaked at 957 MB in the resonance scan. Its row block was also
`512 x n`, and a whole-matrix `np.linalg.norm` built a temporary as large as
the matrix.

**What changed.**

- The cosine neighbour graph reads the pass's own matrix without copying or
  modifying it. It normalises one `1,024 x 4,096` tile at a time, using norms
  computed a block at a time.
- The resonance scan's row block shrinks as the corpus grows, so it holds at
  most 32 MB of similarities: 167 rows at 50,000 fragments, still 512 at
  13,000.
- Every skeleton fragment shares one frozen default `wavelength` and `voice`,
  which saves about 1 KB per fragment.
- Cache metadata is read a row group at a time into slotted records, and
  Arrow's pool returns its freed buffers after each cache read and write.

After the change, the same profile peaks at 740 MB, in the graph phase.

**Results are unchanged.** Equivalence tests pin the tiled graph and the
adaptive scan to the old algorithms (`tests/test_link_stage_memory_envelope.py`).
The 50,000-fragment graph equals the old one exactly: the same 1,996,338
edges. A 50,000-fragment spread vault run through `eddies` before and after
writes byte-identical eddy pages (1,152) and fragment files. Both
13,000-fragment shapes detect the same 296 eddies and count the same
260,029 resonances.

**The host.** As for the first report: the same shared 4-core VM, loaded by
other work. The two 50,000-fragment runs ran concurrently with each other.

Peak RSS in MB, first pass / nothing-changed pass, before (the first report)
and after:

| Fragments, shape | `embeddings` before | `embeddings` after | `eddies` before | `eddies` after |
|---|---|---|---|---|
| 13,000 spread | 364 / 319 | 304 / 304 | 403 / 415 | 308 / 310 |
| 13,000 bunched | 361 / 327 | 301 / 309 | 423 / 420 | 306 / 308 |
| 50,000 spread | 949 / 754 | **692** / **704** | 1,116 / 1,133 | **691** / **695** |
| 50,000 bunched | 941 / 744 | **682** / **685** | 1,106 / 1,122 | **683** / **694** |

CPU seconds, first pass / nothing-changed pass, before and after:

| Fragments, shape | `embeddings` before | `embeddings` after | `eddies` before | `eddies` after |
|---|---|---|---|---|
| 13,000 spread | 8.6 / 2.5 | 9.2 / 2.8 | 40.7 / 6.4 | 45.3 / 6.8 |
| 13,000 bunched | 7.8 / 3.0 | 9.4 / 2.9 | 42.2 / 8.4 | 47.1 / 7.8 |
| 50,000 spread | 63.0 / 10.9 | 75.5 / 11.2 | 200.6 / 68.5 | 208.4 / 77.6 |
| 50,000 bunched | 60.9 / 10.9 | 75.3 / 12.4 | 196.3 / 65.4 | 205.0 / 75.8 |

The other stages, after (CPU seconds and peak RSS in MB, first pass /
nothing-changed pass):

| Fragments, shape | `classify` CPU | `classify` RSS | `threads` CPU | `threads` RSS | First pass CPU |
|---|---|---|---|---|---|
| 13,000 spread | 58.0 / 7.0 | 87 / 85 | 554.7 / 507.9 | 311 / 310 | **667.1** |
| 13,000 bunched | 54.6 / 9.5 | 85 / 86 | ≥ 1,662 / ≥ 1,775 | ≥ 308 / ≥ 308 | ≥ 1,774 |
| 50,000 spread | 193.8 / 25.7 | 126 / 127 | ≥ 1,800 / ≥ 1,800 | ≥ 704 / ≥ 695 | ≥ 2,278 |
| 50,000 bunched | 191.9 / 23.7 | 126 / 127 | ≥ 1,800 / ≥ 1,800 | ≥ 694 / ≥ 694 | ≥ 2,272 |

**Against envelope v1:**

- **Every stage is now at or under 800 MB at 50,000 fragments, in both shapes
  and both passes.** The largest is 704 MB. That includes `threads`, as far as
  it ran: it fell from 732 to 741 MB to 694 to 704 MB with the shared
  skeleton defaults.
- **The cost is CPU.** Smaller tiles and blocks mean more, smaller matrix
  products. At 50,000 fragments the first-pass `embeddings` costs about
  13 CPU-seconds more and `eddies` about 8 more, plus about 10 more on the
  nothing-changed pass. The first-pass gains are under 2% of the
  1,800-second bound.
- **13,000 spread is still within the envelope**: 667 CPU-seconds, about
  3 h 42 min at 5%.
- **50,000 is still outside it, on `threads` CPU alone.** `threads` reaches
  its 1,800-second limit in both shapes, so the first pass exceeds
  1,800 CPU-seconds. That is the epic's remaining work (#2188), and the runs
  exit `3` on `--envelope` naming only `threads` and the first-pass total.
  These runs were measured on a tree without #2299, which landed first and
  vectorised `threads` (section above); the two changes touch different
  stages.

### The local route embeds bodies: 13,000 and 50,000 fragments (#2313, 2026-12-11)

Issue [#2313](https://github.com/Geoffe-Ga/Creek-Vault/issues/2313) turned
the local route to the `TITLE_AND_BODY` recipe: each fragment is embedded from
its title and the first 1,000 characters of its body
([`linking.md`](linking.md#what-is-embedded-on-each-route)). The harness now
runs its link stages under that recipe. Its fake embedder reports the local
route, so the `embeddings` stage reads each fragment's body through the index's
parser, a checkpoint batch at a time, and embeds title plus excerpt. Every
synthetic body is distinct (`--words`, default 150, seeded per fragment). The
fake still stands in for the model, so **model latency is still excluded**,
and a real sentence-transformer encoding 1,000 characters rather than a title
costs more than this shows.

The four reports are committed as
`bench/pipeline-2026-12-11-{13000,50000}-{bunched,spread}-2313.json`. Each
records `run.git_sha` `c2bb5c42047ea0bdac9036898c0254dd8cf47ca2`, a snapshot
of this change's working tree before its documentation was written. Its
`creek/` code is the code the change commits. Each was run as follows:

```bash
./scripts/bench.sh pipeline --fragments N --shape S --stage-cpu-limit 1800 \
    --envelope --out pipeline-N-S-2313.json
```

**The host.** The same shared 4-core VM, loaded by other work (load average
about 9 to 10). The two 50,000-fragment runs ran concurrently with each other,
then the two 13,000-fragment runs. Read CPU seconds and peak RSS.

`embeddings`, first pass / nothing-changed pass, before (titles, the #2300
rows above) and after (title plus body):

| Fragments, shape | CPU before | CPU after | RSS MB before | RSS MB after |
|---|---|---|---|---|
| 13,000 spread | 9.2 / 2.8 | 11.7 / 2.9 | 304 / 304 | 313 / 319 |
| 13,000 bunched | 9.4 / 2.9 | 11.6 / 2.8 | 301 / 309 | 310 / 317 |
| 50,000 spread | 75.5 / 11.2 | 96.5 / 12.8 | 692 / 704 | 704 / 722 |
| 50,000 bunched | 75.3 / 12.4 | 93.8 / 13.0 | 682 / 685 | 696 / 712 |

Whole passes, CPU seconds, and the largest stage's peak RSS in MB (first /
nothing-changed):

| Fragments, shape | First pass | Nothing-changed | At 5% duty | Peak RSS |
|---|---|---|---|---|
| 13,000 spread | 119.5 | 17.6 | 0.7 h | 318 / 319 |
| 13,000 bunched | 123.8 | 16.2 | 0.7 h | 316 / 317 |
| 50,000 spread | 631.4 | 105.8 | 3.5 h | 725 / 731 |
| 50,000 bunched | 655.6 | 102.5 | 3.6 h | 719 / 718 |

**Against envelope v1:**

- **Every run is within it**, and `--envelope` exits `0` for all four. The
  largest stage at 50,000 fragments peaks at 731 MB, under the 800 MB bound;
  the `embeddings` stage peaks at 704 to 722 MB.
- **Reading the bodies costs about 20 CPU-seconds at 50,000 fragments** in the
  first-pass `embeddings` stage (about 28%), and 2 to 3 at 13,000. A
  nothing-changed pass opens no file: every row is fresh, judged from the
  index's hashes, so it costs about what it did.
- **The memory cost is small and bounded.** Only one checkpoint batch's
  excerpts are held at a time (`test_body_text_memory_is_bounded_by_one_batch`
  in `tests/test_embedding_recipe_pass.py`); the stage grew 8 to 27 MB.
- The other stages are where #2299 and #2300 left them; their differences from
  the earlier rows are this host's noise.
