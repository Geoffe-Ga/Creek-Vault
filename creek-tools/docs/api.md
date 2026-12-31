# `creek-tools-api` — the Adepthood `/v1` HTTP application API

`creek-tools-api` serves Creek's Adepthood-facing capabilities over
authenticated HTTP/JSON. It is the **application** adapter.
[`creek-tools-mcp`](mcp.md) remains the **agent** adapter and is unchanged by
this surface — both call the same `creek_mcp.tools.*` functions, so privacy
admission, auditing and idempotency exist exactly once.

The contract is ratified in
[`docs/decisions/2026-07-31-adepthood-http-application-api.md`](../../docs/decisions/2026-07-31-adepthood-http-application-api.md).
Where this page and that document disagree, the ADR wins. The wire vocabulary is
`creek_mcp/api/models.py`; the published fixture bundle Adepthood vendors and
hash-pins is [`docs/contracts/adepthood-v1/`](../../docs/contracts/adepthood-v1/).

## What is implemented today (#1077)

This is a **tracer**: the thinnest end-to-end path that is honest about what it
does and does not yet do.

| Route | Status |
|---|---|
| `GET /v1/capabilities` | **Implemented.** Real handshake — versions, vault readiness, tier model, capability list. |
| `GET /v1/health` | **Implemented.** Readiness only. Not part of the published contract. |
| `PUT /v1/journal-entries/{external_id}` | **Implemented.** Idempotent journal write over the shared `creek.journal` tool — same tier gates, same audit records, same fragment identity as MCP (#1075). From contract `0.52.0` (#2233) the body may carry `revision`, a per-entry integer from 1 to 2^53 - 1 that rises with each write and withdrawal of the entry: a write at or below the entry's tombstone or last applied revision is refused `409 stale_revision` under the journal mutation lock, nothing written. A body without `revision` is served exactly as before; a caller below `0.52` that sends one gets `422 invalid_request`. |
| `DELETE /v1/journal-entries/{external_id}` | **Implemented.** Consumer-scoped, idempotent journal withdrawal. It accepts no body and returns only `{status, tier_ceiling, action}`. A complete `200` means the staged source, fragment, ledger rows, persistent fragment-index mapping, references, voice artifacts, and embedding-cache membership are gone and each removed fragment's latest operational-provenance event is a content-free `withdrawal` tombstone. A shortfall is retryable `503`, never a false success. Equal external-id text from two authenticated consumers names two independent entries, and a foreign id is indistinguishable from an absent one. Single-consumer deployments can erase pre-`0.16` unscoped entries without migrating plaintext. Published at contract `0.16.0` (#1799). From `0.52.0` (#2233) an optional `?revision=N` (canonical decimal, given once) records a durable, content-free tombstone for this consumer and entry before anything is purged; it outlives the purge, never falls, and refuses any later write at or below it. The withdrawal erases whatever the revision. Without the parameter, any query is ignored as before. |
| `POST /v1/reflections` | **Implemented.** Anchored margin notes over the shared `creek.reflect` tool. `ok` / `empty` / `escalate` / every refusal are distinguishable from a closed `status` or `code` enum — **no client needs to parse prose to branch**. `notes[].quote` is the only verbatim-guaranteed field: each is validated as a whitespace-normalised span of the submitted or referenced entry, and a span that is not is dropped rather than returned. `essay` is free model prose and is **never** grounding-checked, which is what `essay_grounded: false` (always present, always `false`) tells you — a client must not present it as the writer's own words. A care-flagged entry returns `status: "escalate"` at HTTP **200** with the full `care_signal`, and the model is never called; an escalation is not an error, because a person in acute distress must not land in a client's error path. An `entry_ref` that is above your ceiling and one that does not resolve are **deliberately indistinguishable** — both are `403 privacy_refused` with the same message, because a caller who could tell them apart could enumerate the corpus (#1077). **A reflection is read beside at most three of the owner's past notes.** They are found by where the entry stands (frequency, phase and dosage) through the fragment index, so the cost does not grow with the vault: a few index reads and at most six files opened ([ADR-0022](architecture/ADR/0022-reflections-read-beside-past-notes.md)). An entry Creek has not placed costs one extra short model call, at the same provider and tier as the reflection, and only when the vault holds placed writing. Each note is one passage of at most 700 characters, admitted only at or below both your ceiling and the entry's own tier. An index that is missing or out of date is built in the background and the reflection answers without past notes, so nobody waits for it: from `0.63` `past_notes_unavailable: true` says so. From `0.63` a note that draws on a past one names it in `past_note`, and the body may carry `journal_external_id` beside `content`. **A config that cannot be loaded is a `503`, and which code depends on where it fails.** The production entry points build the app without an explicit vault path, so the server first resolves its vault from `CREEK_CONFIG`: a stale, schema-invalid or YAML-invalid `CREEK_CONFIG` resolves no vault, and the answer is `503 unavailable` — the operator must fix the config, so a backoff will not clear it. A vault that resolves but whose own `00-Creek-Meta/creek_config.yaml` cannot be loaded (schema-invalid or YAML-invalid), and any config failure when the app is built with an explicit vault path, is `503 temporarily_unavailable` instead, the same as a model provider that cannot be built; a YAML syntax error there was a `500 internal_error` before [#2091](https://github.com/Geoffe-Ga/Creek-Vault/issues/2091). The response and the log name the exception's type only, never the config path; the `unavailable` refusal names no exception at all. |
| `POST /v1/uploads` | **Implemented.** Idempotent **document** upload over the shared `creek.upload` tool — JSON + base64, never multipart. Body is `{filename, content_base64, external_id, timestamp?, tier}`; the extension of `filename` picks the ingestor and there is deliberately **no `source_type` override** (naming a directory-only ingestor for one file is a silent no-op; whole-archive upload is #1525). `external_id` is the idempotency key: re-sending it updates in place and never mints a second fragment. The response publishes **no `tier`**, on purpose — classification is escalate-only, so a `.md` declaring `intimate` in its own frontmatter lands at `intimate` however modest a tier you declared, and a field claiming the resulting tier could only be false or an oracle. A format Creek must not flatten into one blob (`.json`, `.tar`, `.doc`, …) is `415 unsupported_source` carrying the remedy, never a `500` and never a fragment (#1526). One `.json` is not refused (#2148, no contract change — only the set of accepted inputs widened): a file whose **contents** are a ChatGPT `conversations.json`, a Claude export or a Discord channel's `messages.json` is read by that export's ingestor and answers `200` in the shape an export `.zip` does, with `source_type` `chatgpt`, `claude` or `discord` and every fragment in `affected_fragment_ids`. The filename decides nothing, and any other `.json` (a `package.json`, an arbitrary object, malformed JSON) keeps the same `415`, as do `.jsonl` and `.ndjson`. The upload's overwrite gate and its ingest run inside the vault content-mutation lock (#2069); when another writer holds that lock past its bound the route answers `503 temporarily_unavailable` — retryable, the same answer and the same three-field envelope `PUT /v1/journal-entries/{external_id}` gives its own busy refusal — rather than `500 internal_error`, with nothing staged and no lock detail in the body (#2066 wording). Since contract `0.31.0` (#2121) that refusal carries `Retry-After: 30` for a caller declaring `0.31` or later, so a bulk seeder backs off for the advised wait and resends the same `external_id`, which converges. **From contract `0.57.0` (#2308) the body may carry `if_exists`**: `replace` (absent means `replace`) updates a different document already held under `external_id` in place, as every upload always has; `refuse` answers `409 document_exists` instead — terminal, a constant message naming neither the id nor the document — and the staged bytes, ledger, fragment and index are left byte-identical, so the consumer can ask its writer before one file replaces another. "Different" is decided on the decoded bytes against those already staged for the id, under the same content lock as the write, after the tier, #970 overwrite and one-id-one-extension gates; a ledgered id whose staged bytes are gone counts as different. A first upload still answers `created` and identical bytes `unchanged`. An export `.zip`, a loose export `.json` and a Substack `posts.csv` never replace anything, so `if_exists` is accepted there and changes nothing. A caller below `0.57` that sends `if_exists`, either value, gets `422 invalid_request`. Published at contract `0.8.0` (#1524). From contract `0.59.0` (#2129), an upload that meets the content-mutation lock held is answered `202` `{status: "staged", tier_ceiling, external_id, job_id}` and ingested when the lock frees; read its outcome on `GET /v1/jobs/{job_id}`. |
| `POST /v1/upload-bundles` | **Implemented.** Many loose documents in one request (#2309). Body is `{content_base64, tier, timestamp?, members}`: a base64 ZIP under the upload's 10 MiB decoded cap and 1 to 500 `members` of `{path, external_id}`, no path or id repeated, no `if_exists`. The ZIP's file entries must be exactly the declared paths; otherwise, or when the ZIP is unreadable, unsafe or repeats an entry name, the answer is `422 invalid_request` and nothing is written. Each member is processed exactly as `POST /v1/uploads` of `{filename: basename(path), external_id, tier}` would be — same gates, staged path, ledger, pipeline receipt and audit entry — so a member and a lone upload of the same id and bytes are one fragment, and a re-sent bundle answers `unchanged` per member. The `200` answer is one row per member in declared order, `{path, external_id, outcome, fragment_id?, affected_fragment_ids?, code?}`, with `outcome` one of `created`, `updated`, `unchanged`, `refused` (carrying the `code` a lone upload would answer, and only that) or `deferred`. An export archive, a loose export `.json`, a Substack manifest or a subscriber list cannot be a member: it is `refused` with `unsupported_source`, so send it alone to `POST /v1/uploads`. Members run in order under one hold of the content-mutation lock (busy: `503 temporarily_unavailable`, nothing written) and a 45-second soft budget checked between members; the members not started when it is spent are `deferred` with nothing written, so re-send just those. The ZIP is unpacked into a per-request scratch directory that is always removed and is never ingested as a directory, so nothing outside the members is tombed. The tier gate is the upload's: a tier above the ceiling is `privacy_refused`, audited once per declared member. Published at contract `0.58.0` (#2309). |
| `PUT /v1/voice-drafts/{external_id}` | **Implemented.** Idempotently store one AI-authored Voice Draft under a caller-owned key. The deterministic fragment lives under `11-Other-Authors/ai-as-user` with `author=ai`, `author_slug=ai-as-user`, and `voice_weight=0.0`; those values are fixed literals in the response schema, not caller claims. Both incoming and existing tiers are admitted under the canonical ceiling while the mutation lock is held. Published at contract `0.15.0` (#1727). |
| `GET /v1/voice-drafts/{external_id}` | **Implemented.** Recall one admitted Voice Draft. Missing, corrupt, deleted, and above-ceiling resources return the same `privacy_refused` shape; a success returns stored content and fixed AI attribution. Published at contract `0.15.0` (#1727). |
| `DELETE /v1/voice-drafts/{external_id}` | **Implemented.** Retract an admitted Voice Draft, notably when its Adepthood source later becomes `intimate`; no intimate prose is sent to request deletion. Idempotent since contract `0.62.0` (#1854): deleting a draft that is already gone answers the same `200` body with `action: "deleted"`, so retry a lost acknowledgement until you read one. `deleted` means the note, its index row, its cached vectors and its ledger rows were read back as absent; when one cannot be cleared or checked the answer is `503 temporarily_unavailable`, and the same request finishes the work. A draft above your ceiling is still `privacy_refused` and is left alone. A caller declaring `0.61` or earlier is answered `privacy_refused` for an absent draft, as before. A note that already quotes the draft is not rewritten. Published at contract `0.15.0` (#1727). |
| `POST /v1/letters/{external_id}` | **Implemented.** The vault writes one margin note's letter and stores it as the AI-attributed Voice Draft at the same caller-owned id, so a vault-bound writer's letter never needs an app-side provider. Body is `{content, note: {kind, anchor_text, note}, tier, title?}`; `tier` is the source entry's and cannot be `intimate`. A tier above your ceiling is `403 privacy_refused` before any model; acute distress in the entry or the note is a `200` care escalation and the model is never called. Generation routes through the vault's tier-keyed `generation` stage — the same chokepoint, model pin and cloud-consent check reflection uses — so an intimate-routed call is forced local or refused, never egressed. The response carries the letter text and its `fragment_id`; `DELETE /v1/voice-drafts/{external_id}` retracts it. First-writer-wins: a repeat for an id that already holds a letter returns it as `unchanged` with no second model call. An unavailable provider or a blank model turn stores nothing and is retryable `503`. Published at contract `0.17.0` (#1862). |
| `POST /v1/completion-checks` | **Implemented.** Which of the habits and practices you track one entry says were done, read by a model and never by a rule. See [Completion checks](#completion-checks-contract-066). |
| `GET /v1/connectors/drive` | **Implemented.** The read-only Google Drive connector's *state*: `connected` / `not_connected` / `expired` / `unsupported`, the granted OAuth scopes (always `.readonly` — the config refuses anything else), and `can_sync`. **No credential is published and none is accepted**: the response has no field a token could sit in, and the model forbids extras. This is the one route that discloses connection state deliberately — a client cannot render a connect button without it — which is exactly why the other two verbs' refusals disclose nothing. Published at contract `0.9.0` (#1527). |
| `POST /v1/connectors/drive/syncs` | **Implemented.** One **incremental** Drive sync over the existing downloader, followed by an ordinary ledger-backed ingest of whatever it fetched. Takes **no request body** — there is no parameter you could usefully set, and a caller-supplied path or file id would be a way to steer the server at part of the owner's Drive they never asked it to touch. The response is **counts only**: no Drive file name, folder name or id, and no `affected_fragment_ids` — a sync's fragments are the vault owner's content, and a list of them would be a corpus enumeration primitive. Files land at the tier `creek ingest` would give them; the route passes **no** `privacy_tier`, so it cannot make any tier less restrictive. A second sync over an unchanged Drive fetches nothing and writes nothing. Refuses with `503 unavailable` when there is no usable credential, rather than falling through to an OAuth flow that would try to open a browser on the server. The ingest phase runs inside the vault content-mutation lock (never the download); when another writer — a journal write, an upload, a classify or link pass — holds it past its 10-second bound, the sync answers `503 temporarily_unavailable` with `vault content mutation busy`, writes no fragment, and removes no file an earlier sync staged: a file it newly fetched is discarded so the next sync re-downloads it, and a staged file it overwrote (edited in Drive) is kept and ingested by the next sync (#2079). A lock timeout raised *under* the ingest (a fragment-index lock) also answers `503 temporarily_unavailable`, through the request-deadline middleware. That reuses an existing code, so there is no contract bump. Published at contract `0.9.0` (#1527). |
| `POST /v1/connectors/drive/authorizations` | **Implemented.** Begin a Google Drive authorization. Body is `{"redirect_uri": ...}` — **the caller's own** absolute `https` URI, fragment-free; the response is the Google authorization URL to send the user to, plus an opaque single-use `state` that expires. No credential is accepted and none is published: the client secret stays on this host. The scope list is re-validated against the read-only allowlist on the way out, so a remote connect button cannot widen the grant. Published at contract `0.11.0` (#1568, [ADR-0012](./architecture/ADR/0012-remote-google-drive-authorisation.md)). |
| `POST /v1/connectors/drive/authorizations/{state}` | **Implemented.** Complete the authorization: body is `{"code": ...}`, the code Google handed *your* redirect handler. Creek exchanges it server-side — that leg carries the client secret and is why it runs here — writes the credential owner-only, and answers with the ordinary `DriveConnectorStatusResponse`, so you learn the outcome only as connector state. The `redirect_uri` is **not** re-supplied; it is read from the record `state` was issued under. Unknown, replayed, expired and Google-refused authorizations are one `503 unavailable`, byte-identical but for the correlation id. Published at contract `0.11.0` (#1568). |
| `DELETE /v1/connectors/drive` | **Implemented.** Revoke and erase: posts the refresh token to Google's revocation endpoint (the one journey the credential makes, and it is back to its issuer), then overwrites and unlinks the local token file. Idempotent — disconnecting an already-disconnected connector is a `200` reporting the same state. `remote_revoked: false` means finish the job at Google's account page; it does **not** mean the local erase failed, which is a refusal rather than a success. After this, a sync refuses. Published at contract `0.9.0` (#1527). |
| `POST /v1/classifications` | **Implemented.** One **whole-vault** classification pass over the shared `creek.classify` tool, **by the model and nothing else** (#2156). Body is `{method, retier?}`; `method` is required and its one value is `llm`, accepted as a durable job that returns `202 {status: "accepted", job_id, state: "queued"}` immediately (#1605); poll the job route below for its terminal counts. Since `0.42.0` there is no `rules` method and no synchronous `200`: a body naming `rules`, or naming no method (which once defaulted to it), is refused `422 invalid_request` at every served minor and nothing is written. Every eligible fragment goes to the model — the rule classifier's keyword confidence no longer skips the call — and a call that fails writes no verdict: the fragment keeps its previous classification and `complete` is false. A job with no model to run (on a managed vault, a keyless job with no pinned model) fails with `failure_code: "inference_unavailable"` (0.41) instead of silently running the keyword pass; the escalate-only privacy-tier pass still runs first. The worker still calls `classify_tool`, so configured cloud models remain subject to `ModelRouter._enforce_local_for_intimate`: intimate text is redirected to the local provider and never reaches cloud. The declared ceiling is a second limit ([#1748](https://github.com/Geoffe-Ga/Creek-Vault/issues/1748)): a fragment recorded above it is never sent to an off-device model (a cloud vendor, the shared pool or the writer's own key). It is left unclassified and `complete` is false, so send `X-Creek-Tier-Ceiling: personal` to have `personal` fragments classified; repeating the call at `open` changes nothing. There is deliberately **no fragment selector** — the pass is idempotent, so "classify everything" converges on retry, whereas a caller-supplied id list would let a consumer enumerate a corpus it cannot read. **From `0.40.0` the pass can be scoped to the caller's own journal entries** (#2182): `journal_external_ids` names 1 to 100 of the ids the caller wrote under `PUT /v1/journal-entries/{external_id}`, resolved only inside its own journal namespace through the journal ledger, and the pass then visits only the fragments those entries became, parsing nothing else under `01-Fragments`. It is still not a fragment selector: an id that resolves to nothing is skipped silently and the response is the same counts-only body. A scoped pass appends no vault-wide stage-log line (so `GET /v1/pipeline/status` never counts it as covering the uploads), an `llm` one keeps its resolved scope on the durable job, and a caller declaring `0.39` or earlier that sends the field is answered `422 invalid_request`. The result is **counts only**: no fragment id, no path, no prose, and not even the engine's per-fragment error strings (they name files), which collapse into `complete`. `privacy_tiers_assigned: 0` is the expected answer for a network-seeded vault and is not a failure — `POST /v1/uploads` requires an explicit `tier`, so the fragment already carries one. No pass changes a recorded tier; `retier` is accepted and does nothing. When another writer holds the vault content lock past its bound, the accepted `llm` job is already past its `202`: it reads `failed` with `result: null` and `failure_code: "busy"` for a caller declaring `0.29` or later (#2075) — transient, resubmit the same request with backoff; a caller declaring `0.26`–`0.28` is served `failure_code: null` for the same job, and should still resubmit. The private failure reason is `refused: vault content mutation busy`. **A vault config that cannot load is `503 temporarily_unavailable`.** A stale `CREEK_CONFIG`, a schema-invalid config or one YAML cannot parse refuses the pass before the vault is read or audited, where it was a `500 internal_error` before [#2097](https://github.com/Geoffe-Ga/Creek-Vault/issues/2097). Neither the body nor the log names the path; the `creek.classify` refusal names the exception's type only. An `llm` job that meets it reads `failed` with `result: null` and `failure_code: null` — an operator must fix the config, so no resubmit clears it — and its private failure reason is `refused: classification unavailable: <TypeName>`. Published synchronously at contract `0.10.0` (#1570); `llm` jobs at `0.14.0` (#1605); model-only at `0.42.0` (#2156). |
| `POST /v1/links` | **Implemented.** One linker stage over the whole vault, via the shared `creek.link` tool. Body is `{method}`, required and undefaulted because the stages write different artefacts. `eddies` and `threads` answer `202` with a durable job handle for a caller declaring `0.55` or later (#2192), and run detached under the managed-vault CPU pacer; a caller declaring `0.54` or earlier is answered synchronously with `200`. `temporal` was deleted at contract `0.47.0` (#2159) — it scored pairs by a hand-weighted label score and wrote nothing — and a body naming it is `422 invalid_request` at every served minor. `threads` joins on embedding similarity only and answers `503 inference_unavailable` when the pass has no vector at all. Eddy and thread pages are named by a model (the writer's relayed key first, then the vault's `classification` route under the model pin), each member's tier checked first so an INTIMATE member never reaches a non-local model; a page no model could name is written under a placeholder tagged `needs-name` and counted in `names_pending` (from `0.47`). The unbounded O(n²) `embeddings` stage is accepted as a durable job and returns the same `202` handle as an LLM classification (#1605). `eddies` and `threads` may still take minutes on a cold local embedding cache; on the synchronous path (below `0.55`) they are existing write paths, so they run to completion rather than reporting a timeout about work that landed. Every result is counts only. `oversized_discarded` remains explicit because a discarded fragment carries no link at all — data loss a caller must not mistake for a clean pass. When `eddies` or `threads` cannot load the local embedding model — the image has no `embeddings` extra, the model cache is empty and the download is blocked, or a managed pool pin cannot be met — the route answers the static `503 inference_unavailable` (contract `0.41`, #2152; a caller declaring `0.40` or earlier is served the `503 unavailable` it always was) rather than `500 internal_error`. It is never `temporarily_unavailable`, because only operator action clears it (install the extra, populate the cache offline, or pin a pool embedding), so a backoff would never succeed — the same reasoning as the Drive connector's operator-action refusals. Treat it as final for this vault: do not resubmit, and tell the owner the vault cannot do this yet rather than that it will try again. The same model failure on the `embeddings` job records the fixed `refused: embedding model unavailable` as its private failure reason, and the job reads `failed` with `failure_code: "inference_unavailable"` for a caller declaring `0.41` or later (`null` below). The model name, cache path and underlying error stay in the server log (the `creek_mcp.tools.link` record's traceback; the adapter's record carries the response's `request_id`) (#2060, #2065). Content-lock contention is a different condition with a different code: when another writer holds the vault content lock past its bound, the synchronous methods (`eddies`, `threads`) answer `503 temporarily_unavailable` — back off and retry, exactly as `PUT /v1/journal-entries/{external_id}` does — never the operator-action `unavailable` above (#2066). An accepted `embeddings` job that meets the same contention is already past its `202`: it reads `failed` with `result: null` and `failure_code: "busy"` for a caller declaring `0.29` or later (#2075) — transient, resubmit the same request with backoff; a caller declaring `0.26`–`0.28` is served `failure_code: null` for the same job, and should still resubmit. The private failure reason is `refused: vault content mutation busy`. **A vault config that cannot load is `503 temporarily_unavailable`.** A stale `CREEK_CONFIG`, a schema-invalid config or one YAML cannot parse refuses the pass before the vault is read or audited — the code `POST /v1/reflections` gives the same fault — where each was a `500 internal_error` before [#2097](https://github.com/Geoffe-Ga/Creek-Vault/issues/2097). Neither the body nor the log names the path; the `creek.link` refusal names the exception's type only. An `embeddings` job that meets it reads `failed` with `result: null` and `failure_code: null` — an operator must fix the config, so no resubmit clears it — and its private failure reason is `refused: linking unavailable: <TypeName>`. Published synchronously at contract `0.10.0` (#1570); `embeddings` jobs at `0.14.0` (#1605). |
| `GET /v1/jobs/{job_id}` | **Implemented.** Poll one durable pipeline job. The opaque UUID is bound to the authenticated consumer: another consumer and an unknown id both receive the same `503 unavailable`, preventing enumeration. The response contains only `status`, `job_id`, `state`, and a nullable counts-only `result`; state is one of `queued`, `running`, `succeeded`, or `failed`. No fragment id, path, title, prose, or tool error crosses this boundary. Records live under the vault's private state directory and are atomically replaced. If the server restarts while a job is active, the next start resumes it (contract `0.56`, #2203): a poll before the resume has re-queued it reads `queued`, and a job cut off again after its last allowed resume reads `failed` with `failure_code: "interrupted"`. Before `0.56` a restart marked an active job `failed`. Admission is limited to one active detached pipeline job per authenticated consumer; another long-method request first waits, at most the content lock's 10-second bound, for that job to finish and is then admitted; one still running after the wait receives the same static `503 unavailable`, so inexpensive `202` requests cannot fan out unbounded full-vault work (the wait, #2132, makes the outcome depend on whether the job finished within the bound, not on how fast the worker thread happened to be scheduled). A consumer's **synchronous** pass (`eddies`, `threads`) sent while that consumer's own job is active runs after the job, waiting at most the content lock's 10-second bound, so the consumer's passes apply in the order it sent them and, when the job finished within that bound, its next long request is admitted rather than refused (#2132). Another consumer's job never delays it. Published at contract `0.14.0` (#1605). Since contract `0.26.0` (#1877) the body also carries `failure_code`: `"request_key_rejected"` when the writer's request-scoped key (ADR-0015) was refused by its vendor with `401`/`403` — the pass stopped at the first refusal without retrying, and the writer must supply a new key — and, since contract `0.29.0` (#2075), `"busy"` when another writer held the vault content-mutation lock past its bound — transient: the pass takes that lock before touching any fragment and is idempotent, so resubmit the same request with backoff, as the synchronous routes' `503 temporarily_unavailable` advises. Since contract `0.41.0` (#2152) it is `"inference_unavailable"` when no inference route could run the pass: the embedding model cannot load and no pool is live, or an `llm` classification has no reachable provider. That one is final for this vault until its operator adds a model or a pool — **do not resubmit**; say the vault cannot do this yet. Every other outcome, including a vault config that cannot load (operator-side, not cleared by a resubmit), is `null`. Each code is served only from its own minor: a caller declaring `0.26`–`0.28` is served `null` for a busy job, one declaring `0.26`–`0.40` is served `null` for an `inference_unavailable` one, while `request_key_rejected` is served from `0.26`. The `jobs` rows of `GET /v1/pipeline/status` follow the same rule. Callers declaring a minor below `0.26` receive no `failure_code`. |
| `GET /v1/pipeline/status` | **Implemented.** What Creek has done with your uploads, read-only, cheap enough to poll every 10 s. `folders` lists every folder `creek init` scaffolds outside `00-Creek-Meta` — empty ones included — with `count` (every tier; a number names nothing), `last_written_at`, and either `writer`, the subsystem that fills it, or `writer: null` with a closed `writer_reason` (`container`, `owner_curated`, `indexed_at_parent`, `template_example`), so an empty folder that is filling and one that never will read differently. A folder that only a `creek` command fills has its `writer` and `command_line_only` as well, which says why neither `/v1` nor MCP can fill it (see [Folders only the command line fills](#folders-only-the-command-line-fills-contract-068)). A note counts toward the deepest scaffolded folder holding it; hidden and `_`-prefixed files are not notes, and symlinks are not followed. `documents` lists *your* most recent uploads (`?limit=`, default 50, clamped to 200; repeated or unknown parameters are `422`), newest first, each with `external_id`, `filename`, `fragment_path`, `fragment_count` and `stages`: `ingested`, then `classified`, `praxis_scanned` and `linked:<method>` as each whole-vault pass covers it, each `ok`, `partial` (completed but left work for a retry) or `failed` (attempted and refused, with no later success). A pass covers a document when it started at or after the upload landed, so a stage is never claimed early. A document with any fragment above your ceiling is never named; it is counted in `documents_withheld`. So is one with a fragment whose tier cannot be proven — soft-tombed into `10-Liminal/Orphaned`, deleted, or named by a corrupt index entry — which counts as `intimate` rather than dropping out of the judgement. A fragment is resolved wherever ingest files a live one — `01-Fragments`, or `11-Other-Authors/<slug>` for a note naming its `source.author_slug` — so `fragment_path` may start with either (#2125). `jobs` lists your ten newest durable pipeline jobs — classification and link jobs, and from contract `0.62.0` (#2359) voice jobs, with `kind` and `method` `"voice"`; an earlier minor is not sent them, and they do not use up its ten rows; a job no live worker owns reads `failed`, without the read rewriting it. The sources are records, not inference: upload receipts beside the ingest ledger and a stage log the classify and link tools append; erasing a fragment erases its receipt. No body or title crosses. A missing or unlistable vault is `503 unavailable`. `totals` (contract `0.37.0`, #2147) counts your **whole** corpus, whatever `limit` and your ceiling say: `documents` (one per `external_id`, every tier) and `stages`, one `{stage, covered, partial, failed}` row per stage in pipeline order, listed even at zero. The counts are disjoint and follow the outcome each document's own `stages` row carries (`covered` is `ok`), so `documents` minus the three is what a stage has not run over and `stages[ingested].covered` equals `documents`. A count names nothing: `totals` carries no filename, id or path, and is read from the receipts and the stage log without opening a fragment. A caller declaring `0.34`–`0.36` is not sent the key and its body is byte-identical. Served to callers declaring `0.34` or later; an earlier minor is `409 incompatible_version`. Published at contract `0.34.0` (#2124). |
| `GET /v1/wheel` | **Implemented.** The **frequency distribution over the classified corpus** — how many ceiling-admitted fragments sit at each APTITUDE frequency F1–F10, and each frequency's share of the classified total. **This is not a curriculum-progress or fullness measure.** Adepthood's Map validates a ten-member `{aspects: [{stage_number, aspect, fullness}]}` shape from its own 36-week curriculum; that projection is Adepthood's and is owned there (Geoffe-Ga/adepthood#1937). The ten frequencies and the ten stages are the same ten positions, but a share of your notes and a measure of progress are different numbers, and showing one as the other is wrong. An empty or missing corpus is `200` with all ten entries at `count: 0`, never `404` and never an error (#1076). |
| `GET /v1/agent-activity` | **Implemented.** What each connected agent asked your vault for, and when — never what it read. Reads `00-Creek-Meta/audit/mcp.jsonl` and returns `{status, tier_ceiling, skipped, rows: [{consumer, tool, at, outcome}]}`, newest first. `consumer` is the audit stamp, so the app's own `adepthood` calls are listed beside every agent's; nothing is hidden by consumer. `outcome` is `admitted` (the call reached its tool) or `refused` (refused before dispatch: an out-of-profile tool, or a remote ceiling above `personal`). No argument summary, fragment id, path, hash or prose crosses. `?limit=` defaults to 50 and is clamped to 200; `?since=` is an inclusive, offset-bearing lower bound on `at`, and one older than the log returns from the start. A detached composition's `accepted`/`completed` job entries are not separate calls and are not listed. A line the projection cannot read is counted in `skipped` rather than failing the route, and an absent log is `200` with `rows: []`. The chain is read, never rewritten, and not re-verified per request, so the response carries no `chain_verified_at`. Published at contract `0.22.0` (#1968). |
| `GET /v1/export` | **Implemented.** The owner takes their own vault-held content back — the Creek half of adepthood's "Export my data" for a managed vault, where the vault holds the only copy of every imported document. Returns `{status, documents, fragments, skipped, next_cursor}`: each staged upload or attachment as `{document_id, size_bytes, sha256, content_base64, content_included}` (original bytes), then each fragment file under `01-Fragments`, `09-Reference` and `11-Other-Authors` as `{fragment_id, tier, frequency, phase, source_platform, document_id, markdown, content_included}` (the file verbatim). **Every tier crosses, `intimate` included** — this is the one `/v1` read that is not ceiling-governed — so the route answers only the vault's **sole** configured consumer (what a managed vault mounts); any other configuration is `403 privacy_refused` before the vault is read. `?limit=` defaults to 50 and is clamped to 200; a page also carries at most 10 MiB of raw content, and an item larger than that is listed with `content_included: false` rather than dropped. Order is documents then fragments, each by the SHA-256 of its on-disk key; `?cursor=` is the previous page's `next_cursor` (`d-<digest>` or `f-<digest>`), restart-stable and naming no file; `next_cursor: null` marks the last page. A file that claims to be a fragment but cannot be read is counted in `skipped`; plain notes are not fragments and are passed over; symlinks are never followed out of the vault. An absent vault, or a tree that cannot be listed, is `503 unavailable` — never a short `200`. The route logs nothing, and each page appends one content-free `creek.export` audit entry (`has_cursor`, `limit`). Published at contract `0.27.0` (#2033). |
| `POST /v1/voice-profiles` | **Implemented.** Rebuild the owner's voice profiles and register samples without anyone running `creek report --type voice`. Takes **no body**; answers `202` with a job handle, and `GET /v1/jobs/{job_id}` serves the result as `{status, tier_ceiling, profiles, samples_written, samples_removed}` — counts only, never a path, register name, fragment id or sample text. The job runs the same two halves the CLI runs, through one shared body (`creek.generate.voice.run_voice_pass`): per-register profiles under `07-Voice/` and ranked exemplar copies under `07-Voice/Register-Samples/`, deleting copies whose fragment left the corpus (`samples_removed`). On a managed vault the job runs under the managed-vault CPU pacer, as classification and link jobs do: it yields before every fragment it reads and after every sample it writes, which slows the pass but never changes what it writes (#2226). It runs at the caller's ceiling with the collector's intimate consent gate on, so an `intimate` fragment never becomes a sample; borrowed `11-Other-Authors` content and unsafe filenames stay excluded. It holds the vault content-mutation lock, so a pass meeting another writer fails `failure_code: "busy"` (resubmit), and it shares the one-active-job-per-consumer admission (`503 unavailable`). A model judges it (contract `0.50.0`, #2161): which passages a register keeps, and the metaphor families and rhetorical moves a profile lists. From `0.50` the route accepts the writer's relayed key (`X-Creek-Provider` / `X-Creek-Provider-Key`, held in memory for the job's worker only), whose route is asked first, then the vault's own `classification` routes; each passage's own tier is asked of the router chokepoint before a prompt is built. A pass no model could judge still writes each profile's measurements and prunes stale samples, chooses no new sample, and fails `failure_code: "inference_unavailable"`; a failed model call fails it with no code (resubmit); a refused key fails it `request_key_rejected`. Since contract `0.62.0` (#2359) a voice job is a `jobs` row of `GET /v1/pipeline/status`. Published at contract `0.45.0` (#2153). |
| `GET /v1/praxis`, `GET /v1/praxis/{praxis_id}` | **Implemented.** The practices your writing has surfaced in `04-Praxis`, and where each came from. The listing answers `{status, tier_ceiling, pages, keyword_derived}`: at most 100 pages, by cadence (`Daily`, `Seasonal`, `Situational`) then title, each `{praxis_id, cadence, praxis_type, status, title, excerpt, sources: [{fragment_id, title, external_id}], derivation: {potential, cadence}}`. The read answers `{status, tier_ceiling, page, markdown}` for one `praxis_id` (the page's frontmatter id, `praxis-<fragment id>` for a written page). A page is served only when its own `privacy_tier` stamp (missing counts as intimate) and every fragment it was derived from are within your `X-Creek-Tier-Ceiling`; the listing omits anything else, and a missing, ambiguous, opaque or above-ceiling id is the same `403 privacy_refused`, so no id confirms a page exists. `external_id` is your own journal entry's id when the source is an entry you upserted, `null` otherwise. `derivation.potential` is `model` only for a page the writer stamped `derived_by: model` (every page since #2183); older pages say `keyword` until the #2163 reset, and `keyword_derived` counts them. No source body, tier or path crosses; the audit records `has_id` only. Shares its admission with MCP `creek.praxis.read`. Published at contract `0.49.0` (#2184). |
| `GET /v1/access-log` | **Implemented.** The content-free, separately hash-chained record of every request that reached a tool, so it can be copied off the vault and checked on the owner's device (#2210, epic adepthood#3885). Query `after` (rows with a greater `seq`; default 0) and `limit` (default 100, clamped to 500). Answers `{status, rows, head}`: each row is exactly `{seq, at, consumer, tool, outcome, returns_content, on_behalf_of, prev}`, in `seq` order, and `head` is `{seq, hash}` of the whole log (`{0, "000…0"}` when empty). `prev` is the SHA-256 of the previous row's canonical JSON — `json.dumps(row, sort_keys=True, separators=(",", ":"), ensure_ascii=True)` — so re-serialising each row and hashing it re-checks the chain; `head.hash` is the last row's. `returns_content` is true when the answer may carry the owner's writing or prose derived from it (reflections, letters, voice-draft reads, export pages, the wheel, praxis, reading recommendations; over MCP the closed per-tool table in `creek_mcp/access_log.py`), and false for refused calls and counts-only answers. Rows live in `00-Creek-Meta/audit/access.jsonl`, written in the same locked section as each `mcp.jsonl` entry; an anchor `access.head.json` keeps the last head so a truncated file keeps its gap, and a verifier at start logs `access log integrity alert type=<type> count=<n>` and nothing else. Answers only the vault's sole configured consumer (`403 privacy_refused` otherwise), writes nothing, and a vault or log that cannot be read is `503 unavailable`. Published at contract `0.53.0` (#2210). From `0.54.0` (#2213) a row written under an operator grant (`consumer` is `operator-grant:<id>`) also carries `operator_reason` (`owner_requested_support`, `security_incident` or `owner_data_recovery`); the key is absent, never null, on every other row and is part of the hashed line when present. |
| `POST /v1/stand-ins/reset` | **Implemented.** Clears what the removed keyword and rules stand-ins wrote, so the next model pass redoes it (epic #2155). Body `{dry_run}`, required: `true` counts and changes nothing, `false` applies. Answers `{status, dry_run, categories}`, one `{category, cleared, unverified}` per category (`classifications`, `praxis-pages`, `decisions`, `paradoxes`, `voice-lexicon`, `rhetorical-patterns`, `register-samples`, `voice-profiles`, `cluster-names`), counts only. A `classification_method: rules` fragment is reset to `none` with its classification, praxis and audience axes unset; its body, `privacy_tier` and tags are kept. Keyword praxis pages still `proposed`, keyword decisions still `sensing`, rule paradoxes, and voice lexicon, rhetorical-pattern and register-sample notes without `derived_by: model` are removed. So is a `07-Voice/<register>-profile.md` with no `judged` key, unless it was last saved at another time than its own `generated_date` (contract `0.68.0`, #2607; an earlier minor is not sent `voice-profiles`, and its reset leaves those files alone). What cannot be shown to be a stand-in's (an owner-edited note, any thread or eddy title, or a note in any category but `classifications` or `cluster-names` that cannot be read or parsed) is only counted under `unverified`. Model output and the owner's own notes are never touched, and a second apply finds nothing. Answers only the vault's sole configured consumer (`403 privacy_refused` otherwise); holds the content-mutation lock (`503 temporarily_unavailable` when another writer holds it, nothing changed); a missing vault is `503 unavailable`. Nothing runs it automatically. The audit records `dry_run` only. Same body as `creek reset-stand-ins`. Published at contract `0.51.0` (#2163). |

**Every published route is now built, and none of them was ever allowed to
fake it on the way here.** While a route was unbuilt it answered `501
unsupported_capability` rather than a plausible empty success — no fabricated
`fragment_id`, no `action: "unchanged"`, no zeroed wheel that could be misread
as an empty corpus. A stub that looks like success is worse than one that
admits it is unbuilt: the whole reason epic #1071 exists is that every failure
used to collapse into "vault unavailable", indistinguishable from "no vault
configured", and two repositories shipped a contract neither implemented.

The machinery that enforced it is still in place and still tested. **The next**
capability added to `Capability` before its handler exists is mounted to the
same honest `501` and is left out of the advertised list, because both are
driven by the one `IMPLEMENTED_CAPABILITIES` constant. (This sentence used to
say "a fifth". An ordinal baked into prose is exactly what rots — there are six
capabilities now, and the mechanism never depended on the count.)

`GET /v1/capabilities` advertises only the capabilities actually implemented.
Every member of `Capability` is implemented today, so
`IMPLEMENTED_CAPABILITIES` is spelled `frozenset(Capability)` rather than as a
list of names:

<!-- capability-set: v1-capabilities -->
| Capability | Published since contract minor |
|---|---|
| `capabilities` | `0.2` |
| `journal-upsert` | `0.2` |
| `reflections` | `0.2` |
| `wheel` | `0.2` |
| `upload` | `0.8` |
| `drive-connector` | `0.9` |
| `pipeline` | `0.10` |
| `voice-drafts` | `0.15` |
| `journal-withdraw` | `0.16` |
| `letters` | `0.17` |
| `agent-activity` | `0.22` |
| `reading-recommendations` | `0.25` |
| `export` | `0.27` |
| `voice-profiles` | `0.45` |
| `praxis` | `0.49` |
| `stand-in-reset` | `0.51` |
| `access-log` | `0.53` |
| `upload-bundle` | `0.58` |
| `completion-checks` | `0.66` |
<!-- /capability-set -->

**The advertised list is caller-dependent, and the count above is the ceiling,
not the answer.** What a given caller is shown is the intersection of that set
with what its *declared* contract minor published, off `CAPABILITY_SINCE_MINOR`
in `creek_mcp/api/models.py`: a caller declaring `0.2` is shown the first four,
one declaring `0.22` — or declaring no minor at all — is shown all eleven. The
route that serves a withheld capability refuses the same caller off the same
table, so what is hidden here is unreachable there.

The advertised list and the set of routes that answer `501` are driven by that
single constant, `IMPLEMENTED_CAPABILITIES` in `creek_mcp/api/routes.py`, so
they cannot disagree. The table above is machine-checked against the enum by
`tests/test_v1_api_capabilities.py`, along with the committed
`docs/contracts/adepthood-v1/examples/capabilities/success.json` fixture and a
live response — one four-way equality, so a twelfth capability cannot be added
without this page moving with it.

> **On the issue's `not_implemented` spelling.** Issue #1074 was written before
> the contract was ratified and asked for `code: "not_implemented"`. `ErrorCode`
> is a closed, published enum and its member for HTTP 501 is
> `unsupported_capability` — "this capability is not implemented here". Minting
> a second member would change every published JSON Schema and the manifest
> hashes Adepthood pins, for no semantic gain, so `/v1` uses
> `unsupported_capability`.

## Running it

```bash
cd creek-tools
uv sync --all-extras

export CREEK_MCP_CONSUMER_TOKENS="adepthood=$(python -c 'import secrets; print(secrets.token_urlsafe(32))')"
creek-tools-api --config /path/to/creek_config.yaml
```

Equivalent module form, for environments without the console script:

```bash
python -m creek_mcp.httpapi
```

### Flags

| Flag | Default | Meaning |
|---|---|---|
| `--host` | `127.0.0.1` | Bind host. A non-loopback host **requires** TLS; see below. |
| `--port` | `8823` | Bind port. |
| `--config` | unset | Path to `creek_config.yaml`; sets `CREEK_CONFIG` for the process so the vault is resolved the same way the CLI resolves it. |
| `--tls-cert` / `--tls-key` | unset | PEM cert and key. Required together. |
| `--print-openapi` | — | Write the generated OpenAPI document to stdout and exit 0, binding no socket. |

**The default port is deliberately not 8000.** 8000 is both Adepthood's own
backend port and `creek-tools-mcp --transport network`'s default, and the two
Creek adapters are expected to run side by side on one host. A test asserts the
two defaults differ.

## Authentication

`/v1` reuses the MCP surface's bearer-token registry — **the same environment
variable, the same verifier, the same length floor.** It introduces no second
registry and no second floor; two of either is two places to drift out of
lock-step, which is what this epic exists to prevent.

| Variable | Meaning |
|---|---|
| `CREEK_MCP_CONSUMER_TOKENS` | `consumer=token` entries, `;`-separated; a consumer's value may itself be a `,`-separated set of currently-valid tokens (`adepthood=<old>,<new>`) while rotating a secret (#895). Required — there is no anonymous access. |
| `CREEK_MCP_TOKEN_TTL_SECONDS` | Lifetime stamped on a verified token (default 3600). |
| `CREEK_CONFIG` | Path to `creek_config.yaml` (also settable with `--config`). |

Tokens are compared in constant time against every configured token, so a match
leaks no timing signal about which consumer matched. Every token must be at
least **32 characters** (`creek_mcp.token_policy.MIN_TOKEN_LEN`); a shorter one
is refused **at load time** and the server exits non-zero rather than serving a
guessable secret. The refusal names the consumer and the lengths, never the
token value.

Generate and rotate:

```bash
python -c "import secrets; print(secrets.token_urlsafe(32))"
```

**Revocation and rotation are different operations, and both end with the
edited set in force** — within 5 s when it lives in a mounted secret file (the
container image and the Fly vault Machine follow theirs, #1965), at the next
restart when it lives in `CREEK_MCP_CONSUMER_TOKENS`.
`CREEK_MCP_TOKEN_TTL_SECONDS` bounds how long an individually
captured `AccessToken` object stays valid; it does **not** revoke the
underlying shared secret, because the bearer is re-verified and re-issued on
every request.

- **Revocation** is immediate and hard: remove a consumer's entry (or a
  single token from its `,`-separated set) from the secret file, or from
  `CREEK_MCP_CONSUMER_TOKENS` and restart. The credential stops working the
  moment the edited set is in force — there is no overlap and no grace period.
- **Rotation** replaces a secret without downtime by holding two
  currently-valid tokens for one consumer at once (`adepthood=<old>,<new>`)
  while the consumer redeploys onto the new one, then dropping the old one.
  On a secret file it costs no restart; on the environment it costs two.
  Either way the consumer is never locked out mid-swap. Follow the numbered runbook in
  [`docs/mcp.md`](mcp.md#rotating-a-consumers-secret-no-downtime); see also
  [ADR-0009](architecture/ADR/0009-mcp-consumer-token-rotation.md) for why
  the credential is still a static, long-lived secret rather than something
  short-lived.

`/v1` refuses a presented `AccessToken` whose `expires_at` has passed, with the
same `401` and the same body and headers as an unknown token (but for the
correlation id). An answer a caller could tell apart would let the holder of a
captured value learn that it had once been issued. This bounds a *captured
token object*, not the configured secret — the two bullets above are still the
only things that revoke that (#1267).

The MCP transport applies the same rule, from the SDK's bearer middleware on
its own stack. The two gates are not identical, and where they differ **`/v1`
is always the stricter one** — it never serves a credential the MCP transport
would refuse. Two cases differ today:

- **The scheme is matched case-sensitively.** `bearer <valid token>` is a `401`
  on `/v1` and accepted by the MCP transport. RFC 7235 makes the scheme
  case-insensitive, but every normalisation step is a step where two
  equal-looking headers stop being equal, and `/v1` has one client with one
  spelling. **Send `Bearer` exactly.**
- **`expires_at: 0`** is read here as an expiry in 1970 and refused, where the
  SDK reads the falsy integer as *no expiry* and serves it. No Creek verifier
  mints it — the TTL is always positive — so this is unreachable in practice.

Both are pinned as rows in `tests/test_admission_parity.py`, which measures
both gates against one expected-verdict table.

### The authenticated consumer *is* the audit identity

`/v1` derives the audited `consumer` from the verified token's `client_id` and
**accepts no client-supplied `consumer` field** — not in a body, not in a query
string, not in a header. This fixes a live cross-repo bug in which Adepthood
sent the literal string `CREEK_MCP_CONSUMER` (the name of an environment
variable, not a value) as a `consumer` parameter.

### Authentication happens before routing

The bearer check is ASGI middleware mounted **above the router**. An
unauthenticated request to `/v1/wheel`, to `/v1/nonsense` and to `/` all receive
a byte-identical `401` (but for the correlation id):

```http
HTTP/1.1 401 Unauthorized
WWW-Authenticate: Bearer realm="creek"
Content-Type: application/json

{"code":"unauthenticated","message":"the request carried no valid consumer credential","request_id":"…"}
```

No version strings, no capability list, no vault state, no path. An
unauthenticated caller therefore cannot tell an implemented route from an
unimplemented one from a route that does not exist — a `401`-versus-`501`
difference before authentication would be a free surface map.

`GET /v1/health` is behind the same gate. **Operational consequences, both
deliberate:** a load-balancer liveness probe must present a token, or probe TCP
connect instead — there is deliberately no unauthenticated `/healthz`. And a
probe that sends an inadmissible `X-Creek-Tier-Ceiling` gets `422` rather than
the liveness body, because the ceiling gate has no per-route exemption either.
**Configure the probe to send no ceiling header at all**; absent is the
supported spelling and fails closed to `open`.

## Transport confidentiality

Loopback may serve plaintext. A non-loopback bind **without** `--tls-cert` and
`--tls-key` refuses to start — it exits non-zero naming the missing flags, and
never a credential — rather than starting partially and putting bearer tokens on
the wire in cleartext.

This is the same posture `creek-tools-mcp` has enforced since #837, and it is
literally the same code: both adapters call
`creek_mcp.transport_posture.require_transport_confidentiality`. A second copy
would be a second gate free to drift.

**TLS is transport confidentiality only.** It protects bytes in flight. It is
not encryption at rest, not attestation, and not key custody, and it does not
satisfy an intimate-transit contract. That is entirely
[#757](https://github.com/Geoffe-Ga/Creek-Vault/issues/757)'s.

## Caching

Every response `creek-tools-api` builds carries both of these, on every status:

```
Vary: X-Creek-Tier-Ceiling, Authorization, X-Creek-Contract-Version
Cache-Control: no-store
```

Every `/v1` body is computed from three things a cache cannot see in the URL:
the **declared tier ceiling**, the **authenticated consumer**, and the
**declared contract minor**. An entry keyed on none of them — or on only some —
may be handed to a caller the server would have answered differently. The
version token is the concrete one to picture
([#1144](https://github.com/Geoffe-Ga/Creek-Vault/issues/1144)):
`GET /v1/capabilities` answers `status: ok` with the full capability list to a
client declaring a served minor and `status: incompatible` with an empty list to
one declaring a stale minor, from requests identical in every other respect —
so without that token a cache may hand a current client the refusal minted for
an outdated one, on the endpoint every client calls first.
`Cache-Control: no-store` says do not keep it;
`Vary` says that if you keep it anyway, these are the headers that decide
whether it matches. The two answer different failure modes and neither replaces
the other: drop the directive and a compliant cache is free to store, drop the
tokens and a non-compliant one is free to mismatch.

**These are unconditional, not "on authenticated responses".** Bearer
authentication sits above the router, so every published operation is authenticated
anyway; and refusals need the treatment as much as successes. A stored `404`
is the concrete case — it is the one status this surface returns that both is
reachable on any unrouted path and is *heuristically cacheable* under RFC 9110
§15.1, so a conforming shared cache may store and reuse it with no freshness
information at all.

**Scope.** This is a promise about responses the application builds — and since
[#1369](https://github.com/Geoffe-Ga/Creek-Vault/issues/1369) and
[#1370](https://github.com/Geoffe-Ga/Creek-Vault/issues/1370) that is every
response the application emits. The two paths that used to escape it both now
enter the builder: a trailing slash is `404 not_found` rather than the router's
own `307`, and a fault in the outermost middleware is the published
`500 internal_error` rather than a bare `text/plain` page. Both therefore carry
these headers.

**If you front this server with a reverse proxy, do not enable caching on
`/v1`.** The [access-log scope note](#request-logging) applies here too: a proxy
that ignores `no-store` is outside this process and nothing here can stop it.

## Request-scoped provider keys (managed vaults)

Since contract `0.18.0` (#1873, [ADR-0015](architecture/ADR/0015-request-scoped-byok-on-managed-vaults.md)),
`POST /v1/reflections`, `POST /v1/letters/{external_id}`,
`POST /v1/classifications` and, from contract `0.46.0` (#2154),
`POST /v1/links` accept two optional headers:

| Header | Value |
|---|---|
| `X-Creek-Provider` | `anthropic` or `openai` |
| `X-Creek-Provider-Key` | The writer's own key for that vendor |

On a **managed** vault (`CREEK_MANAGED_VAULT` set) the key powers that
request's OPEN and PERSONAL model calls: the vault grounds the entry in the
writer's corpus and voice and sends the prompt to the writer's vendor,
authenticated as the writer. An `llm` classification job carries the key to its
worker in memory, for OPEN and PERSONAL fragments. INTIMATE is never sent: it
is forced onto the local model or refused (`503 temporarily_unavailable` for a
reflection or letter; left unclassified in a classification pass). The
operator's own configured cloud key stays refused.

Send both headers or neither. One alone, a vendor other than these two, or a
value that is not a key is `422 invalid_request`, with the fixed message and
neither header echoed. A self-connected vault ignores well-formed headers.
`GET /v1/capabilities` reports `request_key_providers` (the two vendors on a
managed vault, `[]` otherwise) to a caller declaring `0.18` or later, so check
it before forwarding a key.

On `POST /v1/links` the key is spent on embeddings only when no shared pool
answers, and only with a vendor that publishes an embeddings API: OpenAI
(`text-embedding-3-small`). An Anthropic key embeds nothing, so with no pool
the stage still fails `inference_unavailable`. OPEN and PERSONAL fragment
titles are sent; INTIMATE ones never are, and are counted in the result's
`intimate_skipped`. A refused key is `424 request_key_rejected` on `eddies` and
`threads` and `failure_code: "request_key_rejected"` on an `embeddings` job.
`GET /v1/capabilities` reports `embedding_request_key_providers` (`["openai"]`
on a managed vault, `[]` otherwise) to a caller declaring `0.46` or later. A
caller declaring an earlier minor has the headers ignored on this route.

The key is never written to the vault, the audit log, a log line, an error
body or the persisted job record, and a vendor error raised under it is reduced
to its exception type and HTTP status.

## Privacy tiers

The ceiling arrives on `X-Creek-Tier-Ceiling` and defaults to `open` when absent
— fail closed. See [Caching](#caching) for the two response headers that stop an
intermediary serving one caller's ceiling-filtered response to another.

**`intimate` and `all` are refused at the edge, before any handler runs and
before any vault read is attempted.** `/v1` is remote by construction, so every
caller is capped at `personal` by
`creek_mcp.policy.REMOTE_ADMITTED_CEILINGS` — the transport-neutral owner of
that rule since #1073, shared with the MCP surface rather than reimplemented
here. An inadmissible ceiling is `422 invalid_request`, **not** `403
privacy_refused`: the value came from the caller's own header and no vault
object was resolved or ranked, so `403`'s message ("resolved content exceeds the
declared tier ceiling") would simply be false.

An unrecognised ceiling is refused, never coerced to `open`. Coercion is how a
typo'd or hostile value ends up admitted at *some* ceiling rather than at none.

`intimate` is additionally unreachable *in the type*: `WireTierCeiling` has
exactly two members, so there is no admissible value a producer or consumer
could put on any ceiling or tier position that names it.

**The one exception is the owner's export** (contract `0.27.0`, #2033).
`GET /v1/export` is not ceiling-governed: it returns the owner's content at
every tier, under its own closed enum `ExportTier`, because an export that
withheld `intimate` writing would strand exactly what a person most needs to
take with them. What stands in for the ceiling is *who* may call it: only the
vault's sole configured consumer. `TierModel.intimate_never_egresses` keeps
its `true` and states this scope — no ceiling-governed read returns
`intimate` content.

## Versioning

`/v1` is the HTTP major. Below it, one `contract_version` covers both this
surface and MCP.

Every capability route — `PUT` and `DELETE /v1/journal-entries/{external_id}`,
`POST /v1/reflections`, `GET /v1/wheel`, `POST /v1/uploads`, the five
`/v1/connectors/drive` verbs, `POST /v1/classifications`, `POST /v1/links`,
`GET /v1/jobs/{job_id}`, `GET /v1/pipeline/status`, `GET /v1/agent-activity`, `POST /v1/reading-recommendations`, `POST /v1/completion-checks`, `GET /v1/export`, `POST /v1/voice-profiles`, `GET /v1/praxis` (and `/v1/praxis/{praxis_id}`), `POST /v1/stand-ins/reset` and `GET /v1/access-log`, plus the three verbs on
`/v1/voice-drafts/{external_id}` and `POST /v1/letters/{external_id}` —
require `X-Creek-Contract-Version: <major.minor>`, for example `0.11`. The comparison is
strict membership against the server's `supported_contract_minors`: a missing
header, a full patch version like `0.2.0`, or anything unrecognised is `409
incompatible_version`, refused before any vault read.

The floor of that set is owner decision **R2-5**: Creek always serves its
current minor and the previous minor, at least, and Adepthood moves its pin
only after every vault reports the new minor. The bump order and what a
vault that has not converged sees are in the contract bundle's
[Version overlap policy (R2-5)](../../docs/contracts/adepthood-v1/README.md#version-overlap-policy-r2-5).

That set is a **window, and it widens before it narrows**. It currently holds
`0.17`, `0.16`, `0.15`, `0.14`, `0.13`, `0.12`, `0.11`, `0.10`, `0.9`, `0.8`, `0.7`, `0.6`, `0.5`, `0.4`, `0.3` and
`0.2`. The
`0.3.0`, `0.4.0` and `0.6.0` moves all
came from the MCP surface and changed no `/v1` shape — `0.3.0` added
`creek.upload` (#1023), `0.4.0` gave `creek.purge.*` its `partial` status
(#1246), and `0.6.0` gave `creek.purge.*` the `ledger_rows_removed` and
`meta_artifacts_removed` erasure counters (#1453). `0.5.0` (#1372) is the only
one that moved a `/v1` shape: `JournalUpsertResponse` gained an *optional*
`warnings` field, omitted from the payload entirely when the write produced no
advisory. Every client still sending `0.5`, `0.4`, `0.3` or `0.2` is served
exactly as before.

`0.8.0` (#1524) is the first bump since `0.2.0` that **adds a route**:
`POST /v1/uploads` and the `upload` capability. It still costs an older client
nothing, and that is enforced rather than asserted — `CAPABILITY_SINCE_MINOR`
drives both what `GET /v1/capabilities` lists for a given caller and which
callers `POST /v1/uploads` will answer, so a client pinned below `0.8` is not
told the capability exists and is refused `409 incompatible_version` if it
tries the path anyway. Every shape such a client already knows is
byte-identical. The same bump brings `415` into the published status set, with
the `unsupported_source` code; a client pinned below `0.8` cannot meet it,
because the only route that emits it is the one it cannot reach.

`0.20.0` (#1938) tells you, before you dial, when a model call **without the
writer's key** cannot run here. `GET /v1/capabilities` gains
`keyless_inference`. It is `false` on a managed vault with no shared pool
pinned: such a vault ships no inference runtime and refuses its operator's
cloud key, so a reflection, letter or `method=llm` classification that carries
no `X-Creek-Provider-Key` is refused as `temporarily_unavailable` every time,
and retrying never clears it. When you read `false`, ask the writer for their
own key (or don't offer the call) instead of charging for a pass that cannot
run. `true` means a keyless call may be attempted, not that it will succeed.
`inference_pool: false` cannot tell you this, because a self-connected vault
running its own model reports the same. The field is withheld from a caller
below `0.20`, so every `0.19` response is byte-identical and `0.19` stays in
the window.

`0.19.0` (#1894, [ADR-0016](architecture/ADR/0016-shared-confidential-warm-inference-pool.md))
publishes **where each answer came from**, and the shared inference pool's
admission refusal.

`inference_source` is added to the reflection response, the letter response and
the classification response (which you read inside `JobStatusResponse.result`).
Its value is the route that answered: `pool:creek`, `pool:attested:<vendor>`,
`request_key:<vendor>` or `local`. Treat an answer whose route differs from the
one you disclosed to the writer as a stale-route condition rather than a
success. The field is **absent** rather than guessed in five cases, and they
are one absence on the wire on purpose: your declared minor predates it; the
route is an operator's own cloud key on a self-hosted vault, which this
contract has no name for; the route is the attested GPU-confidential-compute
enclave, which it also has no name for; the route is a self-hosted vault's
pool whose configured vendor no attestation gate covers (#2040); or no model
was called at all, which covers a repeat letter returned as stored. A label the server cannot stand behind would defeat
the only thing the field is for.

`pool:attested:<vendor>` is published only when every content dial to that
vendor's channel is gated, fail closed, on an attestation check — today that is
the attesting Privatemode sidecar (`pool:attested:privatemode`, #1896) — and
the vendor's name alone never earns it (#2040). A **managed** vault whose pool names a
vendor that no gate covers sends nothing at all: the request is refused with
the route's existing unavailable shape, so there is no answer to mislabel.

The enclave is called out separately because it is the absence most likely to
read as a bug. An enclave is *unreadable* — attestation is verified before any
prompt leaves — but it is not *on-device*: the prompt is sent to a remote
endpoint over `https`. `local` would therefore be the one value a socket spy
could contradict, so a vault configured with `llm.generation.provider:
enclave` publishes no `inference_source` instead. Read the absence the way you
read the operator-cloud-key case: the server is telling you it will not name
this route, not that the answer stayed on the device.

`GET /v1/capabilities` gains `inference_pool`, so you can detect the route
*before* dialling rather than inferring it from the first answer.

`rate_limited` joins the error table above. All three additions are withheld
from a caller below `0.19`, so every `0.18` response is byte-identical and
`0.18` stays in the window.

`0.21.0` (#1903 step 6, [ADR-0016](architecture/ADR/0016-shared-confidential-warm-inference-pool.md))
serves `rate_limited` on `POST /v1/letters/{external_id}` as well as on
`POST /v1/reflections`, so **one cap is reported by one surface.**

The cap itself does not move and never was per route: both routes resolve the
same `generation` stage through the same provider chokepoint, so the refusal is
the shared pool's admission decision or your own request key's 429, and a
single budget was already answering both. See the `rate_limited` entry in the
error table for what the code does and does not claim. What `0.19` left split was the
reporting — a cap arriving mid-letter was collapsed into the
`temporarily_unavailable` every other provider failure earns — and a caller
rate limited on one route while being told an outage story on the other is
being told two things about one limit.

The 429 is identical on both: same code, same message, same envelope, same
advisory `Retry-After`. Nothing is stored on that path, so a capped letter
leaves your caller-owned id unwritten and a retry still answers `created`. No
model, field, status or route is added — `429` was already in the published set
— and the refusal is withheld from a caller below `0.21`, which keeps every
`0.20` letter response exactly as `0.20` published it, so `0.20` stays in the
window. It is `0.21` and not `0.20` because `0.20` had already shipped for
`keyless_inference` (#1938): if you negotiated `0.20` for that field you never
agreed to a `429` on a letter, and this contract does not move a published
minor's responses under it.

`0.22.0` (#1968) adds the `agent-activity` capability and `GET
/v1/agent-activity`, a content-free projection of the MCP audit chain for the
person who owns the vault: who asked it for what, when, and whether the call got
past the pre-dispatch gates. It publishes the contract's first **query
parameters**, `limit` and `since`, documented in the OpenAPI document from the
same `AgentActivityQuery` model the handler validates with, so an unknown or
repeated parameter is `422 invalid_request`. Alongside it the MCP adapter now
audits a remote call refused for a ceiling above `personal` as
`"outcome": "refused"` under the tool name only, exactly as it already audited
an out-of-profile call, so an agent reaching for `intimate` shows on the card;
no tool's return shape moves. A `0.21` client knows neither the route nor its
three closed models, so the since-minor gate withholds and refuses it while its
known routes remain byte-identical, and `0.21` stays in the window.

`0.27.0` (#2033) adds the `export` capability and `GET /v1/export`, the
owner's paged export of their own vault-held documents and fragments at every
tier, served only to the vault's sole configured consumer. Five closed models
(`ExportQuery`, `ExportDocument`, `ExportFragment`, `ExportResponse`,
`ExportTier`) widen the contract, and `TierModel.intimate_never_egresses`'s
description now names its scope and this exception. A `0.26` client is
neither told about the route nor served it, and `0.26` stays in the window.
Adepthood can use the route only once its pin reaches `0.27`, which R2-5 lets
it do after every vault reports `0.27`.

`0.28.0` adds one error code, `request_key_rejected`, at HTTP `424`, served on
`POST /v1/reflections` and `POST /v1/letters/{external_id}` when the vendor
refuses the writer's request key. Before, both routes answered that refusal
`503 temporarily_unavailable`. A `0.27` caller is still served that `503`,
byte-identical, and `0.27` stays in the window.

`0.29.0` (#2075) adds one member, `busy`, to the closed `failure_code`
vocabulary of `GET /v1/jobs/{job_id}`: a durable `llm` classification or
`embeddings` link job whose pass timed out on the vault content-mutation lock
reads `failed` with `failure_code: "busy"` — resubmit — where it used to read
`null`. Each code is served from its own minor, so a `0.26`–`0.28` caller is
still served `null` for that job, byte-identical, and `0.28` stays in the
window. Adepthood can rely on `busy` only once its vendored
`VaultJobFailureCode` carries it and its pin reaches `0.29`.

`0.33.0` (#2123) gives `POST /v1/uploads` a second success. A Substack export
uploaded as loose files — adepthood's folder import sends one request per file —
is identified file by file: its `posts.csv` manifest answers `202`
`UploadManifestResponse` (`status: "manifest"`, `source_type: "substack"`,
`manifest_posts`) and writes no fragment, and each `<post_id>.<slug>.html` post
with Substack's markup (or listed in that manifest) answers the usual `200`
with `source_type: "substack"`, filed under `01-Fragments/Writing/Substack`.
A caller declaring `0.32` or earlier is served `415 unsupported_source` for the
manifest instead of the `202` its vendored contract cannot name, and `0.32`
stays in the window. Adepthood can count the manifest as handled only once its
upload result parser accepts the `202` body and its pin reaches `0.33`.

The same export's subscriber lists — `email_list*.csv`, `*.delivers.csv` and
`*.opens.csv` — hold other people's email addresses and are never ingested
(#2133). A `.zip` drops them silently; sent loose, each is answered
`415 unsupported_source` at every declared minor, with nothing staged or
written. Count it as skipped, not failed: it is `terminal`, and deliberate.

`0.35.0` (#2126) says whose voice a letter or reflection is in. The letter
response and the reflection response gain the optional `voice`: `owner` when
the owner's own style shaped the text, `higher_self` when the vault holds none
and the generic Higher Self prompt was used. The style comes only from the
owner's own writing — owner-authored style skills, register samples admitted
at your declared ceiling (as a numeric profile, never their words), and the
voice fingerprint when your ceiling admits `personal` — never from earlier
letters or reflections, and never from borrowed authors. A missing voice is
never a refusal, and neither is one too long to send: when the style would push
the prompt past the shared pool's size cap, the text is written in the generic
prompt and reads `higher_self` (letters since #2143). The entry is never
shortened to make room. A repeat letter reports the voice it was stored with, and a
letter stored before `0.35` reads `higher_self`. A caller below `0.35` cannot
read the field, so it is never sent owner-voiced prose either: its prompt is
the generic Higher Self one, its letters are stored as `higher_self`, its
bodies are byte-identical, and `0.34` stays in the window.

`0.36.0` (#2127) names the threads, eddies and praxis an entry actually
touches. The reflection response gains the optional `related_threads` — at
most two `{id, title, status}`, where `status` is `active`, `dormant` or
`resolved` (from the thread page's `02-Threads/` subfolder) — beside the
`related_praxis` and `related_eddies` it has carried since `0.9`. The letter
response gains all three, chosen for the letter's source entry exactly as a
reflection on the same text would choose them: the entry's nearest corpus
fragments select candidate pages, and a page is named only when one of them
is among its sources, its sources are all on disk, and every one is within
your declared ceiling. An entry that touches nothing returns none of the keys
— they are omitted, never sent empty, and never padded with an unrelated
page. Only titles and labels cross the wire, never a page's body, and the
letter's prompt is unchanged. A refusal or care escalation carries none. The
fields are withheld from a caller below `0.36`, so its bodies are
byte-identical and `0.35` stays in the window.

`0.37.0` (#2147) lets a dashboard say "x of y files" per stage. The
`documents` list on `GET /v1/pipeline/status` is one page (at most 200), so
it could never be counted over a larger corpus. The response gains `totals`:
`documents`, and `stages` with one `{stage, covered, partial, failed}` row for
every stage, zero rows included. Each document is counted by the rule that
builds its own `stages` trail, so the totals and the rows cannot disagree.
Totals ignore `limit` and your ceiling, because a count names nothing, and
they cost no fragment read. The field is withheld from a caller below `0.37`,
so its bodies are byte-identical and `0.36` stays in the window.

`0.41.0` (#2152) lets a client tell a missing model from a transient fault. A
durable job that no inference route could run reads `failed` with
`failure_code: "inference_unavailable"` where it used to read `null`, and the
synchronous `POST /v1/links` stages answer `503 inference_unavailable` where
they answered `503 unavailable`. Both are matched on the tools' fixed reasons
by exact equality, never on vendor text. The code is final for the vault until
its operator adds a model or a pool: do not resubmit. A caller below `0.41` is
served `null` and `unavailable` respectively, byte-identical, and `0.40` stays
in the window. Adepthood can rely on the code only once its vendored
`VaultJobFailureCode` and error-code vocabulary carry it and its pin reaches
`0.41`.

`0.42.0` (#2156) is **breaking**, on purpose: classification is model-only.
`POST /v1/classifications` loses `method=rules` and its synchronous `200`, and
`method` loses its `rules` default and is required, so the route's only
success is the `202` job handle. A body naming `rules`, or naming no method, is
refused `422 invalid_request` at every served minor — not only at `0.42` — and
nothing is written: no keyword pass is ever run in the model's place. That is
the one change in the window that is not byte-identical for an older minor,
and it was taken by refusing the retired request rather than by narrowing the
window, so every other route keeps serving `0.2` to `0.41` unchanged. An `llm`
job now sends every eligible fragment to the model, a failed call writes no
verdict, and a job with no model fails `inference_unavailable` where a managed
vault used to run `rules` and report success. `0.41` stays in the window.

`0.43.0` (#2158) makes praxis potential the model's verdict or nothing. No
keyword table (a task checkbox, a `Decision:` label, two first-person
commitments) runs after the model any more, so a fragment becomes `explicit`,
and gets a `04-Praxis` page, only when the model says so. `praxis_marked`
counts the model's raises, measured from the fragment as loaded, and the
`praxis_scanned` stage names that verdict plus the page post-pass. No body
changes shape; a caller declaring `0.42` reads the same model-only counts, and
`0.42` stays in the window.

`0.44.0` (#2186) makes the model decide a praxis page's type and folder: the
model's `praxis.type` (`habit` → `Daily/`, `commitment` → `Seasonal/`,
`insight` → `Situational/`), never a keyword in the body. An `explicit`
fragment the model gave no type gets no page and counts as one pass error, so
`complete` is `false` and `praxis_scanned` reads `partial` until a later pass
types it. No body changes shape; `0.43` stays in the window.

`0.45.0` (#2153) adds the `voice-profiles` capability and `POST
/v1/voice-profiles`, a durable voice pass whose `GET /v1/jobs/{job_id}` result
is the new counts-only `VoiceProfilesResponse`; `JobStatusResponse.result` may
now carry it. Additive: a caller declaring `0.44` is neither told about nor
served the route, every body it can reach is byte-identical, and `0.44` stays
in the window.

`0.69.0` (#2631) changes no `/v1` shape: the MCP purge tools now say which kept
reports name an erased note. `0.68` stays in the window.

`0.68.0` (#2611, #2607) says two things that were left out. A folder row on `GET
/v1/pipeline/status` may carry `command_line_only`, and `POST
/v1/stand-ins/reset` clears and counts `voice-profiles`. Additive: a caller
declaring `0.67` gets the folder rows and the categories it always got, its reset
leaves the old profiles where they are, and `0.67` stays in the window. See
[Folders only the command line
fills](#folders-only-the-command-line-fills-contract-068).

`0.67.0` (#2531) lets a letter be read beside your course and the owner's past
notes. `POST /v1/letters/{external_id}` takes `course`, `journal_external_id` and
`care`, and its answer may carry `past_notes`. Additive: a caller declaring `0.66`
that sends one of the three is refused `invalid_request`, is sent no `past_notes`,
and `0.66` stays in the window. See [What a letter is read
beside](#what-a-letter-is-read-beside-contract-067).

`0.66.0` (#2392) adds the `completion-checks` capability and `POST
/v1/completion-checks`. Additive: a caller declaring `0.65` is neither told
about nor served the route, and `0.65` stays in the window.

`0.65.0` (#2430) changes no `/v1` shape: the MCP report tool now says why it wrote
nothing. `0.64` stays in the window.

`0.64.0` (#2366, #1606, #1748) changes no `/v1` shape: the new counters are on
the MCP results. One behaviour reaches you. A classification job shows an
off-device model nothing recorded above the ceiling you declare, so declare
`personal`: at `open` those notes are skipped and the job answers `complete:
false`. `0.63` stays in the window.

`0.63.0` (#2288) lets a reflection name the past notes it draws on. A note may
carry `past_note`: `{fragment_id, external_id, title, written_on, relation,
quote}`, with `relation` one of `same_place`, `other_dosage` or `nearest`,
`quote` checked verbatim against that note, and `external_id` your own journal
id when the note is an entry you wrote (`null` otherwise). A past note deleted
or closed to you while the reflection was being written is left out. `past_notes_unavailable: true` means the vault could
not look past notes up this time, not that it has none. Send
`journal_external_id` beside `content`, the id you wrote the entry under, so the
vault does not read the entry beside itself and uses what it already knows about
it. An id that names nothing, or an entry above your ceiling, is ignored without
a sign. Additive: a caller declaring `0.62` is sent neither field, is refused
`422 invalid_request` if it sends the id, and `0.62` stays in the window.

`0.62.0` (#1854, #2359) makes two answers say what happened. `DELETE
/v1/voice-drafts/{external_id}` of a draft that is already gone answers `200`
with `action: "deleted"`, as the first delete did, so a caller that lost the
acknowledgement can retry until it is told. Either way the draft's index row,
cached vectors and ledger rows have been read back as absent first. `GET
/v1/pipeline/status` lists your voice jobs in `jobs`, with `kind` and `method`
`"voice"`. Additive: a caller declaring `0.61` is refused an absent draft and is
not sent voice jobs, as before, and `0.61` stays in the window.

`0.61.0` (#1921) adds `split_route` to the classification response (which you
read inside `JobStatusResponse.result`). `inference_source` there names the
route `open` and `personal` fragments used. When that route may not see
`intimate` content (the pool, a cloud key, a writer's key), `intimate` fragments
go to the vault's own model instead. `split_route: true` means this pass did
that; `false` means every fragment it asked a model about used the named route.
So before telling a writer their entries went to the pool, read both: with
`split_route: true` their intimate entries did not. The key is absent when your
declared minor predates it and on a job recorded before it. `0.60` stays in the
window.

`0.60.0` (#1511, #1923) moves no `/v1` route, field, status or error code.
`GET /v1/capabilities` now serves `inference_pool: true` only when this vault's
own `generation` route is the shared pool, so it agrees with the
`inference_source` of the next answer that carries no writer key; it used to
say `true` wherever a pool was pinned. A reflection's `related_*` fields no
longer name a page selected only by a neighbour that was dropped to fit the
prompt cap. The MCP tools `creek.report` and `creek.reflect` gain keys; see
[mcp.md](mcp.md). `0.59` stays in the window.

`0.59.0` (#2129) stages an upload that meets a busy vault. When the vault
content-mutation lock is held (a classify or link pass, another writer),
`POST /v1/uploads` no longer waits and refuses `503`: it answers `202` with
the new `UploadStagedResponse` (`{status: "staged", tier_ceiling,
external_id, job_id}`) and ingests the upload once the lock frees, through
the code path a synchronous upload takes. The `202` body is published as
`UploadAcceptedResponse` (`manifest` or `staged`, told apart by `status`).
Gates decided before the lock — the call's shape, the tier ceiling, the size
caps — are still answered at once; those decided under it run when the
upload does, and a refusal ends its job `failed` with one of five new
`JobFailureCode` members (`privacy_refused`, `document_exists`,
`unsupported_source`, `invalid_request`, and `purged` when the document was
erased before the upload ran: a purge erases a document's queued copies
too). A whole-vault purge erases the job records as well, so a poll after it is
answered as an unknown id, `503 unavailable`, not `purged`: an erased account
keeps no record that the upload was sent (#2324). Poll `GET /v1/jobs/{job_id}`: its
`result` is the `UploadResponse` (or `UploadManifestResponse`) the route
would have answered. Uploads of one `external_id` land in the order they were
sent; a bundle member whose id has an earlier upload still staged is
`deferred`. At most 100 uploads and 100 MiB wait at once; past either, the
answer is the `503 temporarily_unavailable` it was before. Additive: a caller
declaring `0.58` is answered exactly as before, and `0.58` stays in the
window.

`0.58.0` (#2309) adds the `upload-bundle` capability and
`POST /v1/upload-bundles`: one base64 ZIP with 1 to 500 declared
`{path, external_id}` members, each processed exactly as a lone
`POST /v1/uploads` of `{filename: basename(path), external_id, tier}` would
be, answered with one `{path, external_id, outcome, fragment_id?,
affected_fragment_ids?, code?}` row per member in declared order. The five
`UploadBundle*` wire models are new. Additive: a caller declaring `0.57` is
neither told about nor served the route, and `0.57` stays in the window.

`0.57.0` (#2308) gives `POST /v1/uploads` an optional `if_exists`: `replace`
(the default, and today's behaviour) or `refuse`. With `refuse`, a single
document whose `external_id` already holds different bytes is answered
`409 document_exists` (terminal) and nothing is written. Additive: a request
without `if_exists` is byte-identical at every minor, a caller declaring `0.56`
that sends one is answered `422 invalid_request`, and `0.56` stays in the
window.

`0.56.0` (#2203) resumes a `/v1` job cut off by a process restart, a deploy or
a Machine stop: the vault re-queues it as it starts (one active pass per
consumer, in admission order) and it continues from the work it had finished.
A poll before the resume has re-queued it reads `queued`, not `failed`.
`JobFailureCode` gains `interrupted`, for a job cut off again after its last
allowed resume. Additive: a caller declaring `0.55` is served
`failure_code: null` for that job, and `0.55` stays in the window.

`0.55.0` (#2192) admits `eddies` and `threads` on `POST /v1/links` as durable
jobs, as `embeddings` already is: `202` with a handle, the stage paced on a
managed vault per clustering block and per rewrite batch, and the unchanged
`LinkResponse` as the job's `result`. Additive: no wire model or status moves;
a caller declaring `0.54` is served both stages synchronously as before, and
`0.54` stays in the window.

`0.54.0` (#2213) adds operator grants: an agent access token whose
`client_id` is `operator-grant:<id>` is accepted only with a closed `reason`
claim, a lifetime of at most 24 hours, a `scope` of exactly `vault:read`, and a
revocation check configured on the vault; no static consumer may use the
prefix. Rows written under a grant carry `operator_reason`
(`AccessLogOperatorReason`). Additive: every other row is byte-identical to
`0.53`, and `0.53` stays in the window.

`0.53.0` (#2210) adds the `access-log` capability, `GET /v1/access-log`, the
four `AccessLog*` wire models, and the optional `X-Creek-On-Behalf-Of` header
on every route that requires a contract minor: an opaque session id matching
`^[A-Za-z0-9_-]{1,128}$`, refused `422 invalid_request` before dispatch when
malformed, recorded verbatim as `on_behalf_of` on the request's access rows and
never interpreted. Additive: a caller declaring `0.52` is neither told about
nor served the route, has the header ignored, and `0.52` stays in the window.

`0.52.0` (#2233) adds the optional `revision` to `PUT` and `DELETE
/v1/journal-entries/{external_id}` (body field and query parameter), the
`409 stale_revision` code, the `JournalWithdrawQuery` model and the handshake's
`journal_revisions`. Additive: a request without a revision is served exactly
as before, a caller declaring `0.51` that sends one is refused
`invalid_request` and is told about neither the flag nor the code, and `0.51`
stays in the window.

`0.51.0` (#2163) adds the `stand-in-reset` capability, `POST
/v1/stand-ins/reset`, and the three `StandIn*` wire models. Additive: a caller
declaring `0.50` is neither told about nor served the route, every body it can
reach is byte-identical, and `0.50` stays in the window.

`0.50.0` (#2161) makes the voice pass a model's judgment: `POST
/v1/voice-profiles` accepts the writer's relayed key headers, and a voice job
no model could judge fails `inference_unavailable` (a failed call fails it
with no code, a refused key `request_key_rejected`). No body changes shape;
a caller declaring `0.49` has the headers ignored and `0.49` stays in the
window.

`0.49.0` (#2184) adds the `praxis` capability, `GET /v1/praxis` and `GET
/v1/praxis/{praxis_id}`, and the five `Praxis*` wire models. Additive: a
caller declaring `0.48` is neither told about nor served the routes, every body
it can reach is byte-identical, and `0.48` stays in the window.

`0.48.0` (#2157) moves nothing on `/v1`, which has been model-only since
`0.42`: no route, wire model, status or error code changes, and `0.47` stays
in the window. The break is on the MCP surface only — `creek.classify` accepts
only `method="llm"` and refuses `rules` (see [mcp.md](mcp.md)) — and the keyword
classifier is deleted from the CLI and pipeline behind it.

`0.47.0` (#2159) is breaking for one request: `temporal` leaves `LinkMethod`
(`422 invalid_request` at every served minor) and `linked:temporal` leaves
`PipelineStage`, so the status totals hold six stages. Threads join on
similarity only, and pages are model-named, with `LinkResponse.names_pending`
counting those no model could name. A caller declaring `0.46` is served the
body without `names_pending`; `0.46` stays in the window.

`0.46.0` (#2154) lets `POST /v1/links` embed on the writer's relayed key when
no pool answers (see [Request-scoped provider keys](#request-scoped-provider-keys-managed-vaults)),
adds `LinkResponse.intimate_skipped`, the handshake's
`embedding_request_key_providers` and `424` on the link route. A caller
declaring `0.45` has the headers ignored and is served neither field; `0.45`
stays in the window.

`0.9.0` (#1527) is the second such bump, and the first to publish a capability
served by **three** routes: `drive-connector`, over `GET`/`DELETE
/v1/connectors/drive` and `POST /v1/connectors/drive/syncs`. It is additive in
the same enforced sense — one `CAPABILITY_SINCE_MINOR` entry drives both the
advertised list and the route refusal — and it adds **no error code and no new
status**, so a `0.8` client meets nothing new on any route it already calls. It
is also the first template serving two methods; `GET` and `DELETE` on
`/v1/connectors/drive` are separate published operations.

`0.10.0` (#1570) is the third such bump: `pipeline`, over `POST
/v1/classifications` and `POST /v1/links`. Additive in the same enforced sense,
with **no new error code and no new status**, so a `0.9` client meets nothing
new on any route it already calls. It closes the seeding gap — until it, `/v1`
could ingest and nothing else, so a vault seeded entirely over the network held
fragments with no frequency, no phase and no resonances. It is also the first
**double-digit** minor: compare minors componentwise as integers, never as
text, or `0.10` sorts below `0.8`.

`0.11.0` (#1568) is the first bump that **adds routes without adding a
capability**: `POST /v1/connectors/drive/authorizations` and `POST
/v1/connectors/drive/authorizations/{state}` are served under the existing
`drive-connector`, because a consumer cannot usefully negotiate "may I sync"
apart from "may I connect". So the minor moves — the route set widened — while
the advertised capability list does not, and a client pinned at `0.9` or `0.10`
reaches the new routes if it knows to ask for them. It closes the seeding
epic's last clause: connecting Drive with no CLI and no shell access on the
host. The redirect URI belongs to the **caller**, which is what keeps `/v1`
free of any anonymous path — see
[ADR-0012](./architecture/ADR/0012-remote-google-drive-authorisation.md).

`0.12.0` (#1292) is the mirror of `0.6.0`: a bump that moves **nothing on this
surface at all**. The MCP tool `creek.redact.scan` gained one typed integer key
on its `statistics` object, `files_skipped_symlink` — the count of symlinked
children a scan declined because their target resolved outside the scanned
root. No `/v1` route, capability, wire model, error code or status moves, and
`CONTRACT_MODELS` is unchanged, so a client pinned at `0.11` is answered
byte-identically on every route it calls and `SUPPORTED_CONTRACT_MINORS` widens
to keep serving it. The only thing an HTTP consumer sees is the bundle:
`manifest.json`'s `contract_version` and the two `sha256` rows for
`examples/capabilities/success.json` and `examples/capabilities/empty.json`,
which carry `supported_contract_minors`. No *field* moves on either, and
`schemas/CapabilitiesResponse.schema.json` does not move — that field is an
unconstrained array of strings, so a longer window is not a schema change. A
consumer that hash-pins the manifest must re-pin; one that does not sees
nothing.

`0.13.0` (#874) is the same shape as `0.12.0` and `0.6.0`: a bump that moves
**nothing on this surface at all**. It adds one read-only MCP tool,
`creek.classify.entry`, which reports the classification a named fragment
already carries on disk. No `/v1` route, capability, wire model, error code,
status or schema moves; `CONTRACT_MODELS` is unchanged and no `Capability`
member is added, so a client pinned at `0.12` is answered byte-identically on
every route it calls and `SUPPORTED_CONTRACT_MINORS` widens to keep serving it.
The only thing an HTTP consumer sees is, again, the bundle: `manifest.json`'s
`contract_version` and the two `sha256` rows for
`examples/capabilities/success.json` and `examples/capabilities/empty.json`,
which carry `supported_contract_minors`. No *field* moves on either, and
`schemas/CapabilitiesResponse.schema.json` does not move. A consumer that
hash-pins the manifest must re-pin; one that does not sees nothing.

Publishing that read over `/v1` is deferred deliberately and strands nobody: a
`/v1` client still reaches classification through `POST /v1/classifications`,
published at `0.10.0`, and the per-entry read composes over MCP today because
`creek.journal` returns `fragment_id` as a required field on both transports.

`0.14.0` (#1605) adds the durable pipeline-job surface described above. It
widens the existing `pipeline` capability with one route, two request-enum
members, the `202` success status, and two wire models. A `0.13` consumer's
known short-method requests retain the same `200` bytes, and its vendored enums
cannot express either new long method. `SUPPORTED_CONTRACT_MINORS` therefore
widens again to retain `0.13` rather than stranding it.

`0.15.0` (#1727) adds `voice-drafts` over three verbs on one caller-owned
resource. The upsert is deterministic and idempotent, recall is tier-gated,
and deletion retracts a previously mirrored draft when its source becomes
intimate. Every stored fragment is fixed to AI authorship in
`11-Other-Authors/ai-as-user` with zero voice weight. A `0.14` consumer knows
none of the three routes or five models, so the capability gate withholds and
refuses them while every older route remains byte-identical.

`0.16.0` (#1799) adds `journal-withdraw` and `DELETE
/v1/journal-entries/{external_id}`. Network journal writes are now namespaced
by the authenticated consumer, while a single-consumer deployment can still
address its pre-0.16 unscoped entries. Withdrawal takes no body, never echoes
the id, and treats absent, already-withdrawn, and foreign-owned ids alike. It
uses the purge engine under the same cross-process mutation lock as upsert;
`200` is emitted only after staged plaintext, fragments, references, ledger
rows, persistent fragment-index mappings, and embedding membership verify
absent. That mutation boundary is vault-content-wide: classification, linking,
compilation, and guarded manual-review writes share it across their complete
load-to-write windows. Therefore an already-started writer either commits
before withdrawal (and its output is purged before `200`) or starts after
withdrawal (and cannot load the removed source); it cannot commit a stale
fragment or derived page after the successful withdrawal linearization point.
Long pipeline work may make withdrawal return retryable `503` when the bounded
lock wait expires, but it cannot produce a false `200`. Cache save, scrub, and
membership verification also share their own cross-process lock; a stale linker
snapshot consults the latest provenance event before replacement, so it cannot
restore a row after withdrawal. Stale index mappings
are removed with the writer's locked, atomic compaction primitive, and index
cursors bind to the parsed file's device/inode generation so a live reader
reloads after replacement rather than resuming at a stale byte offset.
Withdrawal appends a content-free `withdrawal` event to the hash-chained
operational provenance log for each removed fragment before the final absence
check; the latest event defines membership and therefore tombstones the
historical write without rewriting the chain. A partial purge, failed index
compaction, failed tombstone append, or unverifiable cache leaves a
digest-keyed, content-free recovery record and returns retryable `503`. A
`0.15` client knows neither the route nor its closed response model, so the
since-minor gate withholds and refuses it while its known routes remain
byte-identical.

`0.17.0` (#1862) adds `letters` and `POST /v1/letters/{external_id}`, the
vault-side half of Adepthood's "vault writes letters" decision: a vault-bound
writer's first letter is written by the vault's own model routing instead of an
app-side provider. The prompt carries only the caller's own entry and note, so
the routing tier is the more sensitive of the declared entry tier and the
ceiling-derived tier; the factory resolves the `generation` stage through the
vault's model router, which forces an intimate call local or refuses it, and
every cloud provider refuses to build without cloud consent. The letter is
stored first-writer-wins as the same AI-attributed Voice Draft the `PUT` route
writes, so the existing `DELETE` retracts it and a lost acknowledgement is
retried for free. The audit row records lengths, the declared tier and the
consumer; the log records a closed-vocabulary outcome; neither carries the
entry, the note, the prompt or the letter. A `0.16` client knows neither the
route nor its three closed models, so the since-minor gate withholds and
refuses it while its known routes remain byte-identical.

Read the window off `GET /v1/capabilities` rather than assuming the newest
minor is the only one accepted.

**Two routes are exempt.** `GET /v1/capabilities` requires nothing on this axis
because the negotiation endpoint must never itself be able to fail to
negotiate — that is the ADR's rule. When a client sends a version this server
cannot serve, capabilities answers `200` with `status: "incompatible"` and the
server's real version strings, so the client can render "upgrade required"
instead of collapsing to "vault unavailable".

`GET /v1/health` is exempt for a different reason: it is not part of the
published contract at all, so there is no contract version for it to negotiate.
Gating liveness on a contract header would mean a client on the wrong version
could not distinguish "the server is down" from "the server is up and we
disagree about versions" — which are the two facts a probe exists to tell
apart.

## Capability states

`GET /v1/capabilities` is always `200` when the server is reachable, the caller
is authenticated, and the request is well formed. Readiness lives in the body's
`status`, never in the status line — **no condition of the server** can move it
off `200`.

A malformed *request* still fails as it would anywhere else: an inadmissible
`X-Creek-Tier-Ceiling` is `422 invalid_request` here too, because the ceiling
gate has no per-route exemption. Omitting the header always works, so a client
is one step from `200`, and `invalid_request` is a distinct code it can tell
apart from every server-side state.

The ADR records the full reasoning. The short version is that **any** per-route
exemption would make an otherwise route-blind security gate route-aware, and
route-blindness is the property worth keeping — what the gate does is a function
of the declared header alone, so reviewing it never means enumerating the route
table. A *degrade-to-`open`* exemption would leak nothing on its own, and is
refused separately: it would repair a bad value instead of leaving it refused,
breaking the standing rule that an absent ceiling fails closed while a bad one
is never coerced into meaning something.

<!-- capability-set: capabilities-states -->
| `status` | `vault.available` | `capabilities` | Meaning |
|---|---|---|---|
| `ok` | `true` | advertised set | Vault present and usable. |
| `uninitialized` | `false` | `[]` | Reachable; no vault scaffolded. Both version strings still present. |
| `incompatible` | `true` or `false` — a real probe result | `[]` | The requested contract minor is not served here. |
| *no body at all* | — | — | Unreachable. A client must map this to its own distinct state and must **not** fold it into `uninitialized`. |
<!-- /capability-set -->

**Row (c)'s `vault.available` used to read `—` in this table and in the ADR's
copy of it. That was wrong (#1150).** `_render` emits `VaultState(available=…)`
at *every* status, and `handle_capabilities` computes `available` from the
readiness probe unconditionally, so an `incompatible` body always carries a
concrete boolean — `—` reads as absent-or-unspecified and it is neither. Only
`capabilities` is emptied for a non-`ok` status. What #1148 changed is the
*audit* half alone: at an unserved minor the probe runs with `audited=False`,
so the poll no longer drives a locked, fsync'd append. The probe itself is kept
deliberately, and the handler's own docstring says why — skipping it would
report `available: false` against a perfectly healthy vault and turn "you are
on an old contract" into "your vault is down". Whether the probe *should* be
reordered away at that status is held open as a design question in
[the MCP ADR's open questions](../../docs/decisions/2026-06-30-adepthood-creek-mcp-contract.md#open-questions-resolve-before-accepted)
— #1150 asked for this table, and #1148, which owned the reordering, is closed
— so the question lives in a document rather than on an issue. What this table
now states is what the code emits.

**A capabilities call against an absent vault is not audited.** There is nowhere
honest to audit it to: `MCPAuditLog.append` creates its own directory tree, so
writing the audit entry would create `00-Creek-Meta/` — the very marker whose
absence is being reported — and the *next* call would then answer `available:
true` for a vault nobody ever initialised. So the handler probes with
`creek_mcp.tools.handshake.vault_available` and only enters `handshake_tool`
once a vault genuinely exists. The equivalent bug on the MCP `creek.handshake`
tool is tracked separately.

## Errors

Every error body is exactly `{code, message, request_id}` and nothing else.
`message` is a constant looked up from the code — never interpolated with caller
or vault data, because a refusal that varies with its input is an
existence-and-rank oracle. Clients must branch on `code`, never parse prose.

| `code` | HTTP | Retry |
|---|---|---|
| `unauthenticated` | 401 | terminal |
| `invalid_request` | 422 | terminal |
| `incompatible_version` | 409 | terminal |
| `privacy_refused` | 403 | terminal |
| `not_found` | 404 | terminal |
| `unsupported_capability` | 501 | terminal |
| `unsupported_source` | 415 | terminal |
| `unavailable` | 503 | retry after operator action |
| `temporarily_unavailable` | 503 | retry with backoff |
| `rate_limited` | 429 | retry with backoff |
| `request_key_rejected` | 424 | terminal |
| `inference_unavailable` | 503 | retry after operator action |
| `stale_revision` | 409 | terminal |
| `document_exists` | 409 | terminal |
| `internal_error` | 500 | retry with backoff |

Retry policy is the static published table (`retry-policy.json`), a pure
function of `code`. There is no `retryable` field on the wire, ever.

**`temporarily_unavailable` says when to come back.** Since contract
`0.31.0` (#2121) every `503 temporarily_unavailable` served to a caller
declaring `0.31` or later carries an advisory `Retry-After: 30` (integer
delta-seconds), whichever layer refused — a route meeting the vault
content-mutation lock, the concurrency shedder, or the request deadline. The
commonest cause is another writer holding that lock past the request's
10-second bound. A classify or link pass no longer holds it for its whole run
(#2202): it takes the lock a batch at a time, lets it go for its model calls
and between batches, and defers to a writer already waiting, so an upload,
journal write or pipeline request arriving mid-pass waits for at most one
batch and is normally admitted rather than refused. Back off for the
advised wait and resend the same request; every write route is idempotent on
its `external_id`, so a resend converges. The value is a constant, not a
figure derived from the running pass, for the reason `rate_limited`'s is, and
like that header it is outside `retry-policy.json`. `unavailable`, which
shares `503`, carries no `Retry-After`: it needs an operator. A caller
declaring `0.30` or earlier receives no header, exactly as before.

**`rate_limited` is your own allowance, not an outage.** Added at contract
`0.19.0` (#1894, [ADR-0016](architecture/ADR/0016-shared-confidential-warm-inference-pool.md)),
it means a rate limit rather than an outage. It is reachable on
`POST /v1/reflections` since `0.19.0` and on `POST /v1/letters/{external_id}`
since `0.21.0` (#1903 step 6), and documented on both in the OpenAPI document,
including its `Retry-After` header. `POST /v1/classifications` keeps its
existing refusal shapes — its model work is accepted as a `202` job, so it
cannot refuse admission in the response that admits it. It is a separate code
from
`temporarily_unavailable` because the two want different client behaviour: a
cap clears by waiting, and the writer should be shown a wait rather than an
outage. It carries an advisory `Retry-After` header, which is deliberately
**outside** `retry-policy.json`: that table says *whether* to retry and is a
contract fact; the header says *when* and is a hint. The message says nothing
about how much of your allowance is spent, and the header is a constant — a
number derived from this vault's own recent model use would answer "how busy
is this vault?" to anyone willing to probe. It is served **only** to a caller
declaring the minor its route began serving it at — `0.19` for reflections,
`0.21` for letters — and an older minor receives the
`503 temporarily_unavailable` it has always received for a shed request. For a
pre-`0.19` caller that is the only spelling its vendored vocabulary has; for a
`0.20` caller asking for a letter it is the version window holding, because the
document that minor published records no 429 on that route.

**`request_key_rejected` means the writer's own key, and only that.** Added at
contract `0.28.0` ([ADR-0015](architecture/ADR/0015-request-scoped-byok-on-managed-vaults.md)),
it is served on `POST /v1/reflections` and `POST /v1/letters/{external_id}`
when the vendor answered the key you sent in `X-Creek-Provider-Key` with
`401` or `403`. It is terminal: the same key fails the same way on every
attempt, so ask the writer for a new key rather than retrying. The status is
`424 Failed Dependency` because the request failed when the vendor call it
depended on failed, and because the OpenAPI document carries one response
object per status, so it cannot share `503` with `temporarily_unavailable`.
The message is a constant and carries nothing from the vendor's reply. A
request without a key never earns it: the operator's own refused key is still
`503 temporarily_unavailable`. A caller declaring a minor below `0.28` is
served `503 temporarily_unavailable` for a refused key, as before. A
classification job reports the same fact as `failure_code:
"request_key_rejected"` on `GET /v1/jobs/{job_id}` (since `0.26.0`).

**`inference_unavailable` means this vault has no model for the request.**
Added at contract `0.41.0` (#2152), it is served on the synchronous
`POST /v1/links` stages (`eddies`, `threads`) when the embedding model cannot
load and no pool is live. It shares `503` and its retry disposition with
`unavailable`, of which it is the narrower statement: the vault is readable,
and what is missing is a model. It is final for this vault until its operator
adds a model or a pool, so do not resubmit and do not promise a retry. Like
`unavailable` it carries no `Retry-After`, and like it the OpenAPI document
records no response for it, because one status carries one documented
response. The message is a constant: the model name, cache path and loader
error stay in the server log. A caller declaring a minor below `0.41` is
served `503 unavailable`, as before. A durable job reports the same fact as
`failure_code: "inference_unavailable"` on `GET /v1/jobs/{job_id}`.

**What `rate_limited` actually is, stated precisely, because two plausible
readings of it are wrong.**

*The vault owns no limiter.* There is no hourly counter and no in-flight
counter anywhere in Creek: a `429` is relayed, not minted. It is the shared
inference pool's own HTTP `429`, or a `429` from whichever vendor the call
reached — the key you sent on this request, or, on a self-hosted vault, the
operator's own cloud key. So read the code as "the thing that would have
answered this call refused to admit it, and waiting may clear that", and do
**not** read it as a quota this vault is keeping for you.

*It is one budget across both routes, and that part is provable here.* Both
model-backed routes resolve the one `generation` stage through the same
provider chokepoint, and the request Creek sends the pool carries `model`,
`prompt`, `tier` and `deadline_ms` and **no route, verb or capability** — so
the pool cannot be holding a per-route budget even in principle. A cap met on a
reflection is the same cap on a letter, which is exactly why the two report it
identically. Whether that budget is scoped per vault or per account is a
pool-side fact this contract does not publish, so do not build on either.

*Not every refusal to serve a request is this code.* The two concurrency limits
in front of every route — the global one and the per-consumer one — still shed
as `503 temporarily_unavailable`, on these two routes as on all the others.
They are about how many requests this process is carrying right now, not about
an allowance, and nothing about them changed here. Handle `503` on the
model-backed routes as you always have; `429` is the narrower, newer story.

**`unsupported_source` is about the caller's own filename, never the vault.**
It was the only code added between contract `0.2.0` and `0.19.0` (it arrived
at `0.8.0`, #1524) and is the only one that can be emitted by exactly one route,
`POST /v1/uploads`. It means the extension names a structured format Creek
must not flatten into one document — a conversation export, an archive, a
legacy binary Office file — and its message is the one place on this surface
where a refusal carries a *remedy*, because a refusal that does not say what to
do instead is one the caller retries verbatim. It is `terminal`: the same bytes
under the same name will never succeed.

**`not_found` is a routing code, never a content code.** It means "no such
endpoint on this server". It is never emitted for a vault object: a caller who
could distinguish "no such fragment" from "you may not see this fragment" could
enumerate the corpus one id at a time without reading a byte of it. Every
vault-object non-answer collapses to `403 privacy_refused` with one fixed
reason. A method mismatch (`PUT /v1/wheel`) also renders `404`, because `405` is
not in the contract's published status set.

**`HEAD` is not served, on any path (#1143).** `HEAD /v1/health`,
`HEAD /v1/capabilities`, `HEAD /v1/wheel` and `HEAD /v1/connectors/drive`
answered `200` up to this change and answer `404 not_found` after it. They were
never declared: Starlette adds `HEAD` wherever `GET` is, so four operations
existed on the wire with no route spec, no schema, no documentation and no
test — and the set had already grown from two to four with nobody deciding to
add them. **Use `GET`.** Nothing is lost by it: authentication sits above the
router, so an anonymous `HEAD` probe already got `401` and was never usable as a
credential-free liveness check, and any caller holding a token can read the
whole of `GET /v1/health`, whose body is a single small object. `HEAD` was also
not the cheap existence check it looks like — the framework runs the full
handler and discards the body, so `HEAD /v1/capabilities` was taking the audit
log's file lock and `fsync` for a response nobody read.

**A trailing slash is `404`, not a redirect (#1369).** `GET /v1/health/` is not
a path this server serves, and it is answered as one. The router's default
`307` was wrong twice over: `307` is outside the published status set, so a
conforming client reads it as "unreachable" the same way it would a `405`; and
the redirect is issued *above* the contract-version gate, so a client speaking a
minor this server does not serve was handed a URL to retry instead of
`409 incompatible_version`. Send the canonical path.

**`404` is keyed on the routing statuses, not on the exception class.** The two
answers the router can reach — `404` for a path it does not serve and `405` for
a verb it does not serve on a path it does — are the only ones that become
`not_found`. Any *other* internal `HTTPException` is a bug in this server rather
than a routing outcome, because every published refusal is returned through the
error table and none is ever raised; it therefore takes the error boundary's
path and renders `500 internal_error`, with the traceback going to the operator
log and nothing but the constant envelope going to the caller. Folding those
into `404` instead would have made the promise directly above this paragraph
false, and would have hidden the fault from the operator as well as the client.

## Hardening

| Limit | Default | Behaviour when exceeded |
|---|---|---|
| Request body size | 1 MiB, except `POST /v1/uploads` at ~13.4 MiB and `POST /v1/upload-bundles` at ~14.2 MiB (the upload's cap plus a 1.6 KiB envelope per declared member) | `422 invalid_request`. Enforced on `Content-Length` *and* on streamed bytes, so a chunked request cannot bypass it, and the body is never buffered past the cap. The upload route declares its own cap (`ROUTE_BODY_CAPS`, keyed on the literal path) because base64 of the tool's 10 MiB document limit does not fit in a limit sized for a journal entry — matching the 10 MiB cap Adepthood already enforces. Raising the *global* cap instead would let every route commit that memory; lowering `max_body_bytes` therefore does **not** lower the upload route, whose cap is published contract. |
| Request body message count | cap &divide; 256 B, floor 64 | `422 invalid_request`, the same code and the same retry disposition as an oversize body. Bytes alone do not bound the buffer: it is a list of ASGI messages, each costing its own dict, keys and values, so a body arriving in enough small chunks commits far more memory than its size suggests. The ceiling is derived from the byte cap rather than fixed, so a route that raises its own cap raises this with it and an ordinary chunked upload never approaches it. |
| Per-request timeout, **read routes** | 30 s | `503 temporarily_unavailable`. `GET /v1/capabilities`, `GET /v1/wheel`, `GET /v1/connectors/drive`, `GET /v1/health` and `POST /v1/reflections` mutate no vault state, so the deadline is enforced: the caller is answered on time and the abandoned worker thread has nothing to tear. (Since #2200 the wheel and reflections may build or refresh the derived fragment index, `00-Creek-Meta/index.sqlite3`; each write is one SQLite transaction, so an abandoned thread cannot leave it half-written, and it is rebuilt from the markdown whenever it cannot be trusted.) **Being answered is not the same as the work stopping.** `READ_ABANDONS_ON_CANCEL` returns your slot at 30 s while that worker thread keeps running to completion. For `POST /v1/reflections`, one session lock serialises grounding: the first cold pass fills a bounded in-memory vector cache, and queued retries reuse it rather than duplicating the same fragment embeds. The model and parquet are also loaded once per process, and the request-scoped corpus view parses each fragment at most once per request: entry resolution opens only the files the fragment index names for the id, provenance reads the index, and only the grounder's lexical ranking parses every corpus body (#2200). |
| Per-request timeout, **write routes** | **not enforced** | The caller waits for the real answer. `PUT /v1/journal-entries/{external_id}`, `POST /v1/uploads`, the Voice Draft `PUT`/`DELETE` verbs, the Drive write verbs, and the synchronous methods on `POST /v1/classifications` / `POST /v1/links` mutate the vault, and a Python thread cannot be cancelled — only detached. Shedding one mid-mutation would hand the client a `503` about a write that in fact landed. The `llm` and `embeddings` methods are different: they durably queue and return `202` without holding the request. `GET /v1/jobs/{job_id}` also uses the write-safe path because the first poll after a restart may transition an orphaned active record to `failed`. |
| Concurrent requests | 32 | `503 temporarily_unavailable`. |

There are two concurrency ceilings, and they answer different questions. The
process-global one sits **above** authentication, so a flood of unauthenticated
requests is shed before the server pays for a single token comparison. The
per-consumer one sits immediately **below** authentication and bounds what any
one configured consumer can hold in flight, so a loud consumer can no longer
take the last slot from a quiet one. Keep the process ceiling at or above the
sum of the per-consumer ones and both properties hold at once.

Both refusals are byte-identical `503 temporarily_unavailable` but for the
`request_id`. There is deliberately no "you specifically are over quota" code:
the retry disposition is the same either way, and a distinguishable refusal
would tell a caller something about the other consumers' traffic.

The identity a quota is keyed on is never client-supplied. `consumer` is the
verified token's `client_id`, which is a key of the operator-configured token
map — so one issued credential buys exactly one bucket, and a name that map
does not hold is shed rather than granted one of its own.

Note what a per-consumer ceiling does **not** bound: how long a slot is held.
A write route runs to completion past the deadline (see above), and
`POST /v1/links` on a cold embedding cache is minutes of work.

It does not bound **detached** work either. A read route past its deadline has
returned its slot to you while its worker thread keeps running, so the work in
flight for a consumer can exceed the slots that consumer holds — retrying a slow
`POST /v1/reflections` is the case that reaches this. What bounds it is not the
quota but the size of one reflection: a few index reads, at most six files opened
and at most two model calls, whatever the size of the vault. The one longer job,
building a missing index, runs once at a time per app however many reflections
ask for it.

**The per-request timeout is a cancel scope evaluated on the event loop**,
so it can only fire while the loop is free to run it. That is why
`GET /v1/capabilities`'s readiness probe is dispatched to a worker thread
rather than awaited inline — otherwise a blocked loop would mean the
deadline could never be reached, let alone enforced, on the one endpoint
every client calls first.

Dispatching to a worker is necessary but not sufficient, and this document
previously claimed more than the code delivered. `anyio.to_thread.run_sync`
defers cancellation until the worker returns unless it is told otherwise, so
until #1109 the deadline fired on **no** route at all: measured on this stack,
a 0.25 s deadline against a 1.2 s tool returned `200` in 1.223 s — the real
answer, late, with no `503` anywhere. What each route now declares, at its
dispatch site, is which of the two answers it wants
(`creek_mcp.httpapi.deadline`):

* A **read** takes the enforced deadline. The caller gets its `503` on time.
  The worker keeps running to completion in the background — nothing can
  cancel a Python thread — but a half-finished read has nothing to tear, so
  abandoning it costs only the thread.
* A **write** does not. Abandoning a detached write thread while answering
  `503` would report a failure for a mutation that in fact landed, and a
  client that retried on that `503` would be retrying against a vault it had
  been told was untouched. Consistency beats boundedness here, so the row
  above says "not enforced" rather than publishing a bound these routes cannot
  keep.

Neither case is cancellation, and no code here should be read as promising
that it is.

### Request logging

One structured line per request carrying method, **route template**, consumer,
status and duration. It never records a request body, a token, or a fragment id
— and it logs the route *template* (`/v1/journal-entries/{external_id}`), never
the concrete path, so an identifier does not reach this log through the URL.
That sentence is about *this* log line; the two paragraphs below say what it
takes for the process as a whole to keep the promise, and where the promise
stops. Read all three, because the first on its own was once true of Creek's
own middleware while the process still published identifiers elsewhere.

**That guarantee is about the whole process, not just Creek's own
middleware.** `creek-tools-api` starts uvicorn with `access_log=False`,
because uvicorn ships its own access logger — on by default — that runs
*alongside* the middleware above, not instead of it, and writes the client
address and the concrete path with its query string on every request:
`INFO: 127.0.0.1:59272 - "PUT /v1/journal-entries/zz-sentinel-external-id-9x7q-zz HTTP/1.1" 200 OK`.
Left on, that second logger would republish the caller's IP and a
consumer-chosen identifier on every sync — making the promise above false
without a single line of Creek's own code being wrong.

**Scope: this is a promise about `creek-tools-api` itself, not about
whatever sits in front of it.** A reverse proxy, load balancer, or TLS
terminator placed in front of this server logs the full request line by
default, and that log lives outside this process — nothing here can redact
it. An operator who fronts `creek-tools-api` with one must suppress or
template the path at that layer too; the guarantee above does not, and
cannot, reach past the process boundary.

This is ordinary stdlib logging, deliberately **not** the vault audit log. An
audit entry per request would put a hash-chained write on an unauthenticated
path (a denial-of-service amplifier) and would pollute the tool-invocation
trail.

### Fault logging

A `500` also writes one `ERROR` record, with the traceback, to a **second**
logger: `creek_mcp.httpapi.error`. It carries the `request_id` and nothing
else about the request — route and consumer are already on the access line,
joined by that same id.

The response body does not change: the caller still gets exactly
`{code, message, request_id}` with the constant `internal_error` message, and
never the traceback, the exception class or a source path. The traceback is for
the operator; without it a `500` is a fault that can be counted but not
diagnosed.

**Route the two loggers separately.** The access line is five fields chosen to
be safe to ship. A traceback carries whatever the exception's own message
carried, which can include vault content — so it wants its own handler,
destination and retention rather than inheriting the access log's.

### Content-free logs

On a managed vault (`CREEK_MANAGED_VAULT` set) every log record the process
makes is **content-free**: an attached traceback keeps its frames, as
`file:line function`, and each exception in its chain becomes its type name
alone — no message, no `args`, no chained message, no locals. An exception
passed as a log argument becomes its type name too, and the payload-logging
third-party trees (`mcp`, `sse_starlette`) keep their templates but not their
arguments. Uncaught exceptions in any thread are written to stderr the same
way. A managed vault cannot turn this off.

A self-hosted vault keeps full tracebacks by default, since its operator is the
owner. Set `CREEK_CONTENT_FREE_LOGS=1` (or `true`/`yes`) to opt in. The rule
lives in `creek_mcp/content_free_logs.py`; `tests/test_log_content_canary.py`
proves it against every `/v1` failure path and an MCP tool failure.

### ASGI scopes

The server answers `http` and relays `lifespan`. Any other scope type — a
`websocket`, or anything a future server introduces — is **refused at the
outermost middleware** rather than passed down. A passthrough written as
"anything that is not `http`" would hand the first `websocket` route anyone
mounted a path through the whole stack with no authentication, no ceiling gate
and no access line, and the router would answer it rather than error. There is
no `ws://` surface today; the allowlist is what keeps that true by
construction.

## OpenAPI

```bash
creek-tools-api --print-openapi > openapi.json
```

The document is generated from the Pydantic models in `creek_mcp/api/models.py`
plus the route table in `creek_mcp/api/routes.py` — **not** by introspecting a
live framework app. That is the point: a framework's generated OpenAPI is a
function of the framework's version, so a routine dependency upgrade would
silently rewrite a document a consumer has pinned. Generating from our own
models makes it a function of our models alone. It is also why `/v1` uses
Starlette rather than FastAPI (see the ADR's "HTTP framework" section for all
four reasons).

**The document declares the bearer requirement it has always enforced (#1371).**
`components.securitySchemes.bearerAuth` is an OpenAPI `http`/`bearer` scheme —
the `Authorization` header, by RFC 7235 — and a document-level `security`
requirement applies it to every operation, including `GET /v1/health`. No
operation opts out, because none of them is anonymous: the bearer check sits
above the router. A client generated from this document therefore ships with a
place to put the credential.

**Path parameters are published with their bounds (#1132).** `{external_id}`
carries `minLength`, `maxLength` (the same `MAX_EXTERNAL_ID_CHARS` both write
surfaces enforce) and a `pattern` excluding ASCII control characters, `DEL` and
`/`. The pattern is deliberately looser than the server's own
`admissible_external_id` — which also refuses whitespace-only ids and
non-printable characters outside ASCII — because a published constraint tighter
than the server would make a generated client refuse, client-side, an id the
vault already holds.

**The document is generated on demand and is not committed.** Its agreement with
the published bundle is pinned by tests rather than by a second stored artifact:
every `components/schemas/<Model>` in the generated document is checked against
the committed `docs/contracts/adepthood-v1/schemas/<Model>.schema.json` read
from disk, modulo one mechanical `$defs` → `components/schemas` reference
rewrite that the two formats require. The document's `(path, method)` set is
checked against the routes actually mounted on the app, so a route added without
a `RouteSpec` turns the test red.

**Decision (2026-08-21, #1111): the document stays generated-on-demand.** It
does not join `build_bundle()`, and no `openapi.json` is committed. Four
reasons, in the order that decided it:

1. **Committing it is a consumer-visible contract event, not a docs change.**
   Every file under `docs/contracts/adepthood-v1/` is generated by
   `build_bundle()`, and `manifest.json` carries a per-file sha256. Adding
   `openapi.json` adds a manifest row and therefore rewrites the manifest's own
   bytes and hash — and the manifest is the artifact Adepthood pins. That is a
   coordinated re-pin on the consumer side, which is a different kind of change
   from publishing a document.
2. **The residual gap is narrow.** `tests/test_v1_api_openapi.py` already pins
   five properties of the generated document: schema-by-schema equality with
   the committed `schemas/<Model>.schema.json` (modulo the mechanical `$defs` →
   `components/schemas` rewrite), the same for hoisted definitions, that every
   `$ref` resolves, that the `(path, method)` set equals the routes mounted on
   the app, and that every documented status is in the published closed set.
   What is unpinned is only the *file* an operator vendors after running
   `--print-openapi`.
3. **Determinism is not the blocker, and that is worth recording as a fact
   rather than a worry.** `creek_mcp/httpapi/cli.py` prints
   `json.dumps(build_openapi(), indent=2, sort_keys=True)` — the same canonical
   form `creek_mcp/api/bundle.py`'s `_serialise` uses, plus a trailing newline.
   So committing it remains cheap whenever it is taken up; it is declined on
   contract-event grounds, not on flappiness grounds.
4. **A zero-manifest-cost middle option stays available.** Publishing
   `openapi.json` as an asset on a rolling GitHub Release would give an
   operator something to diff a vendored copy against without touching the
   pinned bundle at all.

Stated plainly, and unchanged by the decision: the *file* an operator generates
is not hash-pinned the way the fixture bundle is; only its schema content is
pinned, by the tests above.

**The revisit trigger, because "at the next contract minor" already came and
went twice.** Minors `0.8.0` (#1524), `0.9.0` (#1527/#873), `0.10.0`
(#1570), `0.11.0` (#1568), `0.12.0` (#1292) and `0.13.0` (#874) have each
re-published the bundle since #1111 was filed, so waiting for a free moment is
not a plan. The trigger is recorded in
[`docs/decisions/2026-07-31-adepthood-http-application-api.md`](../../docs/decisions/2026-07-31-adepthood-http-application-api.md)
— a document consulted at every bump, unlike an issue — and reads: *at the next
minor that re-publishes the bundle, either add `openapi.json` to
`build_bundle()` or restate this decision in that minor's change-log row.*

## Why the adapter is not in `creek_mcp/api/`

`creek_mcp/api/` holds the published contract artifacts — the wire models, the
route table, the fixture-bundle builder and the OpenAPI generator — and a test
AST-sweeps it to prove none of them imports a web framework. That invariant is
what guarantees the published schemas and the OpenAPI document are functions of
our Pydantic models alone.

The Starlette adapter therefore lives beside it, in `creek_mcp/httpapi/`, rather
than under it. The sweep stays whole.

### Folders only the command line fills (contract 0.68)

`GET /v1/pipeline/status` marks a folder with `command_line_only` when its writer
runs only from a `creek` command on the vault's own machine. A managed vault has
no command line, so there the folder stays empty however long you wait. Show it
as "not filled on this vault", never as waiting. On a vault whose owner also runs
`creek`, it may hold notes, and `count` says so.

| `command_line_only` | Folders | Why |
|---|---|---|
| `no_remote_command` | `10-Liminal/Compost`, `10-Liminal/Compost/Review` | Only `creek compost scan` fills them. No route or MCP tool runs it. |
| `above_remote_ceiling` | `10-Liminal/Compost/intimate-stubs` | It holds the full text of an answer saved as `intimate` with `creek save`, and no remote caller may declare a ceiling above `personal`. |
| `needs_whole_source` | `10-Liminal/Orphaned` | It fills when Creek reads a whole folder again and finds a file gone. A managed vault is sent one document at a time ([ADR-0020](architecture/ADR/0020-orphan-tombing-stays-off-the-managed-surface.md)). |

The key is absent, never `null`, on every other row. A folder without it may
still need you to ask for its report first; `writer` names which one.

### What a letter is read beside (contract 0.67)

`POST /v1/letters/{external_id}` takes three more optional fields:

- `course`: at most 80 pieces of your course, each `{frequency, phase?, title,
  text}`, `text` being at most 1,200 characters. Send the whole map. The vault
  uses only the pieces about the place the entry stands on it, so you never have
  to know that place, and it stores none of them.
- `journal_external_id`: the id you wrote the entry under. The vault then reads
  it beside notes other than itself and uses the labels it saved for it.
- `care`: `true` when your own screen flagged the entry. The letter is then a
  careful one: no place on the map, no course, no past note. The vault's own care
  guard runs either way.

The entry is placed on the wavelength by its saved labels, or else by one short
model call, so a letter may cost two calls. At most three of the owner's past
notes are shown to the writer, by the rules a reflection keeps (contract 0.63,
[ADR-0022](architecture/ADR/0022-reflections-read-beside-past-notes.md)). The two
newest letters are shown too, so that this one doesn't repeat them.

The answer's `past_notes` lists every past note the letter was shown, whether or
not it speaks of it, as `{fragment_id, external_id}`. `external_id` is your own
journal id, or `null` for a note you did not write. **When you delete one of
those pages, delete the letter you keep.** The vault erases its own copy when it
purges the page. A repeat that answers `action: "unchanged"` carries the same
list. The field is absent when the letter was shown none.

A past note that is erased while its letter is being written stops that letter:
nothing is kept, and the answer is `503 temporarily_unavailable`.

### Completion checks (contract 0.66)

`POST /v1/completion-checks` accepts `{content, tier, candidates}`: one entry
(at most 50,000 characters), its privacy level, and up to 60 `{index, name, kind,
unit?}` with distinct indexes, `kind` being `habit` or `practice`.

It answers `{status, hits, inference_source?}`. Each hit is `{index, quote,
amount?, unit?, when?}`: an index you sent, a quote found word for word in the
entry, and any amount, unit or day phrase as the writer put it, never converted
or resolved. Things planned, wished for or avoided are not hits. Two hits may
rest on the same sentence.

A model decides. `status: "checked"` with no hits means a model read the entry
and found nothing done. `status: "not_checked"` means the entry carried a care
signal and no model was asked. With no model, or an answer that cannot be read,
the route refuses with `503`; `429` and `424` mean what they do on a reflection,
and a writer's request key is used the same way. An intimate entry stays on the
local route or is refused.

The vault reads no fragment for this, stores nothing from the request, and logs
neither the entry nor the names. The audit row holds the number of candidates.

### Grounded reading recommendations (contract 0.25)

`POST /v1/reading-recommendations` accepts `{catalog_version, readings,
sources}`. Each reading is `{content_id, title, content}` (up to six, with a
1,500-character excerpt); each source is `{entry_id, tier, content}` (up to
three, at most 2,000 characters each, `open` or `personal`). The consumer owns
source authorization and reading availability. IDs must be unique. The fully
serialized prompt, including the shared care policy, must fit the pool cap.

The configured generation router used by letters chooses at most one offered
reading. A successful answer contains `{status: "ok", recommendation:
{content_id, entry_id, quote, reason, benefit}, inference_source?}`; IDs and the
verbatim source quote are independently validated. Weak evidence or a care
signal returns `status: "empty"`. Rate limits return 429; generation outages
return 503. No writer request key is forwarded for this background offer.

The stable public reading prefix precedes personal context to permit the
configured provider's prompt caching. Results are cached in memory for ten
minutes, bounded to 128 entries, isolated by vault and complete request/model
revision. Concurrent polling coalesces. Journal mutations invalidate before and
after completion, and generation crossing an invalidation or request
cancellation cannot restore an old result. No prompt is persisted by this cache.
