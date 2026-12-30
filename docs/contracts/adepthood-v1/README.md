# Adepthood `/v1` contract bundle

This directory is the published, machine-checkable contract for the
Adepthood HTTP application API. It exists so a consumer — chiefly the
Adepthood client — can validate against Creek's actual wire shapes without
running Creek's own test suite. The decision behind this surface, including
the versioning rule, the error taxonomy, and the oracle-avoidance reasoning
that shapes several fixtures, is
[`../../decisions/2026-07-31-adepthood-http-application-api.md`](../../decisions/2026-07-31-adepthood-http-application-api.md).
Read that document first; this README is the manual for the *bundle*, not a
restatement of the contract it documents.

## This file is the one hand-written thing in this directory

Every other file under `docs/contracts/adepthood-v1/` is **generated** by
`build_bundle()` in
[`creek_mcp/api/bundle.py`](../../../creek-tools/creek_mcp/api/bundle.py)
from the Pydantic models in
[`creek_mcp/api/models.py`](../../../creek-tools/creek_mcp/api/models.py).
`tests/test_adepthood_contract_models.py::test_committed_bundle_equals_a_fresh_build`
asserts the committed bytes are byte-identical to a fresh `build_bundle()`
call. If you find yourself about to hand-edit a `schemas/*.json`, an
`examples/**/*.json`, `retry-policy.json`, or `manifest.json`: don't — edit
the model or the fixture payload in `creek_mcp/api/bundle.py` instead and
regenerate. A hand-edited generated file will fail that round-trip test the
next time it runs.

## Layout

```
adepthood-v1/
├── README.md                          # this file — hand-written, not covered by the round-trip test
├── manifest.json                      # contract_version, ontology_version, and a sha256 per generated file
├── retry-policy.json                  # {code: disposition} — the whole answer to "should I retry this error?"
├── schemas/
│   └── <ModelName>.schema.json        # one JSON Schema per CONTRACT_MODELS entry
├── discovery/
│   ├── agent-mcp-ready.json           # ready vault with its public OAuth MCP resource and issuer
│   └── agent-mcp-unavailable.json     # ready vault with agent_mcp: null
├── pipeline-status/
│   ├── success.json                   # GET /v1/pipeline/status: a landed upload part-way through linking
│   └── empty.json                     # a fresh vault: every folder listed, each empty
└── examples/
    └── <capability>/
        └── <state>.json               # one fixture per (capability, state) cell
```

## The owner's export (`export`, contract `0.27`)

`GET /v1/export?cursor=&limit=` pages through the owner's own vault-held
content: `documents` (each staged upload or attachment as its original bytes,
`content_base64` plus `sha256`) and then `fragments` (each fragment file
verbatim as `markdown`, with `tier`, `frequency`, `phase`, `source_platform`
and the `document_id` it was ingested from). Pages hold at most `limit` items
(default 50, clamped to 200) and 10 MiB of raw content; an item larger than
that is listed with `content_included: false` and null content. Follow
`next_cursor` until it is `null`. The cursor is `d-` or `f-` plus a SHA-256
order key: opaque, restart-stable, and it names no file, so it is safe in a
logged URL. Any caller but the vault's sole configured consumer gets
`403 privacy_refused`; a vault that cannot be read is `503 unavailable` —
treat that as "vault unavailable", never as an empty export.

## A reflection that remembers (contract `0.63`)

A margin note may carry `past_note`: the owner's own earlier note it draws on,
as `fragment_id`, `external_id`, `title`, `written_on` (a day), `relation` and
`quote`. `external_id` is your own journal id when the past note is an entry you
wrote, and `null` otherwise; `title` is `null` for a journal page nobody named.
For a page you wrote, check that entry on your side before you show or
store the quote, and remove the quote when the entry is deleted or closed. The
`quote` was checked verbatim against that note, so it may be shown as the
writer's words. `note` itself is still the model's prose. `relation` says why
the past note was read beside the entry: `same_place` (the same frequency, phase
and dosage), `other_dosage` (the same place on its other side) or `nearest`.
`past_note` is absent, never `null`, when a note draws on none.

Send `journal_external_id` with `content`: the id you wrote the entry under with
`PUT /v1/journal-entries/{external_id}`. Without it the vault treats the text
as new: it spends one short model call to place it, and may read an edited entry
beside its own saved copy. An id the vault does not know, or an entry above the
ceiling you declare, is ignored and the answer does not say so.
`past_notes_unavailable: true` means the lookup could not run this time.

## Deleting a draft that is already gone (contract `0.62`)

`DELETE /v1/voice-drafts/{external_id}` is idempotent from `0.62` (#1854). An
absent draft answers the same `200` body a delete does, `action: "deleted"`, so
a withdrawal whose acknowledgement was lost is retried until it is confirmed.
`deleted` is a statement about the vault, not about the call: the draft's note,
index row, cached vectors and ledger rows were read back as absent before the
answer was sent. Two answers are not a confirmation. `503
temporarily_unavailable` means part of that could not be cleared or checked;
send the same request again. `403 privacy_refused` means a draft is there and is
above your ceiling; it was not touched, so raise the ceiling you declare. Notes
that already quote the draft are not rewritten. A caller below `0.62` is
answered `privacy_refused` for an absent draft and cannot tell the two apart, so
declare `0.62` on this route before relying on a retry.

## An upload during a pipeline pass is staged (contract `0.59`)

While a classify or link pass holds the vault, `POST /v1/uploads` answers
`202` with `{status: "staged", tier_ceiling, external_id, job_id}` instead of
`503`. Do not resend it: the vault ingests it when the pass lets go, and
`GET /v1/jobs/{job_id}` reports the outcome. On `succeeded`, `result` is the
`UploadResponse` the upload would have answered (or `UploadManifestResponse`
for a Substack `posts.csv`). On `failed`, `failure_code` says why:
`privacy_refused` (do not resend), `document_exists` (an `if_exists: refuse`
upload met a different document), `unsupported_source` (count it skipped),
`invalid_request` (do not resend it unchanged), `purged` (the owner erased
the document before it ran; do not resend, and drop any copy kept for the
retry), or `null` for a server fault. After a purge of the **whole vault** the
job itself is gone and the poll answers `503 unavailable`, as for an id this
vault never issued: an erased account keeps no mark that an upload was sent
(#2324). A caller that erased the vault should stop polling its jobs.
Everything that can be decided before the vault is free — a malformed body, a
tier above your ceiling, an oversize document — is still answered at once and
never staged. Uploads of one `external_id` land in the order you sent them.
When 100 uploads or 100 MiB are already waiting, you get the `503
temporarily_unavailable` with `Retry-After` you got before. A caller below
`0.59` is answered exactly as before.

## Folders only the command line fills (`pipeline`, contract `0.68`)

A folder row of `GET /v1/pipeline/status` that carries `command_line_only` is
filled only by a `creek` command on the vault's own machine
(`pipeline-status/success.json`). A managed vault has none, so show the folder as
not filled on this vault, never as waiting. The value says why:
`no_remote_command`, `above_remote_ceiling` or `needs_whole_source`. The key is
absent, never `null`, on every other row, and on every row for a caller below
`0.68`.

## What a letter is read beside (`letters`, contract `0.67`)

`POST /v1/letters/{external_id}` takes your `course`, the entry's
`journal_external_id` and a `care` flag, all optional. Send the whole course: the
vault uses only what is about the place the entry stands, and stores none of it.
`past_notes` in the answer names every past note the letter was shown, quoted or
not (`examples/letters/success.json`). When one of them is your own page
(`external_id` is not `null`) and you delete it, delete the letter you keep too.
With `care: true` the letter is a careful one, read beside nothing.

## Which tracked habits an entry says were done (`completion-checks`, contract `0.66`)

`POST /v1/completion-checks` takes one entry, its tier and up to 60 habits and
practices the caller tracks, each with an `index` of the caller's choosing. A
hit names one of those indexes and quotes the entry word for word; `amount`,
`unit` and `when` are the writer's own, never converted or resolved
(`examples/completion-checks/`). `status: "not_checked"` means the entry carried
a care signal and no model was asked. Show it as "not checked", never as nothing
done, and treat every refusal the same way.

## Many loose documents in one request (`upload-bundle`, contract `0.58`)

`POST /v1/upload-bundles` takes one base64 ZIP and its declared members,
`[{path, external_id}]` (1 to 500, no path or id repeated), with the `tier`
every member is filed at. The ZIP's file entries must be exactly the declared
paths, or the request is `422 invalid_request` and nothing is written. Each
member is processed exactly as `POST /v1/uploads` of
`{filename: basename(path), external_id, tier}` would be, so use the same
`external_id` you would have sent alone: a member and a lone upload of the same
id and bytes are one fragment, and re-sending answers `unchanged`. The answer
is one row per member, in declared order (`examples/upload-bundle/`). A
`refused` row carries the `code` a lone upload would have answered — an export
archive, a loose export `.json`, a Substack manifest or a subscriber list is
`unsupported_source` here, so send those alone to `/v1/uploads`. A `deferred`
row was not started before the 45-second budget ran out and nothing of it was
written: re-send just the deferred members. `if_exists` is not accepted on a
bundle. A caller below `0.58` is neither told about nor served the route.

## Refusing to replace a different document (contract `0.57`)

`POST /v1/uploads` takes an optional `if_exists`: `replace` (the default, and
the only behaviour before `0.57`) or `refuse`. Send `refuse` when a second
file might share the first one's `external_id` — two different `notes.md`
files, say. If the id already holds different bytes, Creek answers
`409 document_exists` (terminal: do not resend the same bytes with `refuse`)
and writes nothing; the vault still holds the first document, byte for byte.
Ask the writer, then send again with `replace`, or under a new id. A first
upload still answers `created`, and identical bytes still answer `unchanged`:
re-sending is never a conflict. The refusal names neither the id nor the
document. An export archive, a loose export `.json` and a Substack `posts.csv`
never replace anything, so `if_exists` is accepted there and changes nothing.
A caller below `0.57` that sends `if_exists`, either value, is refused
`invalid_request`; without it every minor is served exactly as before.

## Jobs resume after a restart (contract `0.56`)

A job whose vault process stopped mid-pass — a restart, a deploy, a Machine
stop — is re-queued when the vault next starts and continues from the work it
had finished. Keep polling `GET /v1/jobs/{job_id}`: it reads `queued` until the
resumed pass is claimed, then `running`, then a terminal state; do not
resubmit. A resumed job carries no request key (keys are never stored), so a
pass that needed the writer's key ends `failed` with `inference_unavailable`;
resubmit it with the key. A job cut off again after its third resume ends
`failed` with `failure_code: "interrupted"` (from `0.56`; `null` below): the
finished work is kept, so resubmit once, and tell the owner if it is
interrupted again.

## Cluster link stages are jobs (contract `0.55`)

From `0.55`, `POST /v1/links` with `eddies` or `threads` answers `202` with a
job handle, as `embeddings` always has: poll `GET /v1/jobs/{job_id}` until it
is `succeeded` or `failed`. The job's `result` is the same `LinkResponse` the
synchronous route returned, and a failed job carries the `failure_code` an
`embeddings` job uses. On a managed vault the stage runs paced to its CPU
budget, so it takes longer in wall time; do not resubmit a running job — a
second long request while it runs is `503 unavailable`. A caller declaring
`0.54` or earlier is still answered synchronously with `200`.

## The access log (`access-log`, contract `0.53`)

`GET /v1/access-log?after=&limit=` pages through the vault's content-free
access record: one row per audited request, exactly `{seq, at, consumer, tool,
outcome, returns_content, on_behalf_of, prev}`, in `seq` order, plus `head:
{seq, hash}` of the whole log. `prev` is the SHA-256 of the previous row's
canonical JSON (sorted keys, `(",", ":")` separators, ASCII escapes; 64 zeroes
for the first row) and `head.hash` is the last row's, so a consumer that
stores the rows can re-derive the chain and a device that remembers the last
head it saw can tell if history it already saw has changed. Follow it with
`after=<last seq>`; `limit` defaults to 100 and is clamped to 500. Only the
vault's sole configured consumer is served (`403 privacy_refused` otherwise).
From `0.53` every route that requires a minor also accepts an optional
`X-Creek-On-Behalf-Of` (`^[A-Za-z0-9_-]{1,128}$`, else `422
invalid_request`), recorded on that request's rows as `on_behalf_of`.

From `0.54` a row written under an operator grant — `consumer` is
`operator-grant:<id>` — also carries `operator_reason`
(`owner_requested_support`, `security_incident` or `owner_data_recovery`).
The key is absent, never null, on every other row, and is part of the hashed
line when present: re-serialise each row with exactly the keys it was served
with.

## Pipeline status (`pipeline`, contract `0.34`; `totals` at `0.37`, `command_line_only` at `0.68`)

`GET /v1/pipeline/status?limit=` answers "what has Creek done with my
uploads?". `folders` lists every scaffolded ontology folder, empty ones
included, with `count`, `last_written_at`, and either `writer` or
`writer: null` plus a closed `writer_reason` — so an empty folder that is
filling reads differently from one nothing writes. `documents` lists the
caller's own most recent uploads (`limit` default 50, clamped to 200), each
with a `stages` trail (`ingested`, then `classified`, `praxis_scanned`,
`linked:<method>`, each `ok` / `partial` / `failed`). A document above the
caller's ceiling is never named; it is counted in `documents_withheld`.
`jobs` lists the caller's newest durable pipeline jobs; from `0.62` (#2359)
voice jobs are among them, with `kind` and `method` `"voice"`. The route is
served only to a caller declaring `0.34` or later.

`totals` (contract `0.37`) counts the caller's **whole** corpus, whatever
`limit` and the ceiling say: `documents`, and one `stages` row per stage, in
pipeline order and listed even at zero, with disjoint `covered` (`ok`),
`partial` and `failed` counts. `documents` minus the three is what a stage
has not run over, and `stages[ingested].covered` equals `documents`. Use it
for "x of y files" per stage; the `documents` list is one page. A caller
declaring `0.34`–`0.36` is not sent the key. Its two examples live under
`pipeline-status/`, outside the capability/state matrix (the `pipeline` cells
show its two write verbs), hashed by the same manifest and validated against
[`PipelineStatusResponse.schema.json`](schemas/PipelineStatusResponse.schema.json).

## A pass no model can run (`inference_unavailable`, contract `0.41`)

A durable pipeline job that failed because the vault has no inference route
for it — the embedding model cannot load and no pool is live, or an `llm`
classification has no reachable provider — reads `failed` with
`failure_code: "inference_unavailable"` on `GET /v1/jobs/{job_id}` and on the
`jobs` rows of `GET /v1/pipeline/status`. The synchronous `POST /v1/links`
stages answer the same condition `503` with `code: "inference_unavailable"`;
[`retry-policy.json`](retry-policy.json) gives it
`retry_after_operator_action`.

It is final for that vault until its operator adds a model or a pool. Do not
resubmit, and do not tell the owner it will be tried again: say the vault
cannot do this yet. The body names no model, path or vendor. A caller
declaring `0.40` or earlier is served what its minor published instead:
`failure_code: null` on the job, `503 unavailable` on the link route.

## Resetting stand-in output (contract `0.51`; `voice-profiles` at `0.68`)

`POST /v1/stand-ins/reset` (capability `stand-in-reset`) clears what the
removed keyword and rules stand-ins wrote, so the next model pass redoes it.
Always send `{"dry_run": true}` first and show the owner the counts; apply
with `{"dry_run": false}` only on their explicit say-so — it cannot be undone.
Each category reports `cleared` (removed or reset, or would be) and
`unverified` (possibly a stand-in's, but Creek cannot prove it, so it is left
alone). The route answers only a vault's sole configured consumer (`403
privacy_refused` otherwise) and is `503 temporarily_unavailable` while another
writer holds the vault (retry). Counts only: no path, id or title crosses. A
caller below `0.51` is neither told about nor served the route.

From `0.68` the categories include `voice-profiles`: the
`07-Voice/<register>-profile.md` files the removed keyword report wrote. One the
owner has saved again since is `unverified` and kept. A caller below `0.68` is not
sent the category, and its reset leaves those files alone, so a preview never
leaves out something that applying would remove.

## Ordering a journal write after a withdrawal (contract `0.52`)

Send a per-entry `revision` on every `PUT` (body field `revision`) and `DELETE`
(`?revision=N`) of a journal entry, rising with each change you make to it; a
withdrawal may reuse the revision of the write it withdraws. Creek keeps, per
consumer and entry, the highest revision written and the highest withdrawn,
and refuses a write at or below either with `409 stale_revision` (terminal: do
not resend that revision). So a write whose answer you lost cannot recreate an
entry you have since withdrawn. A withdrawal always erases, whatever its
revision. The handshake's `journal_revisions: true` says the server honours
this. Without a revision both verbs behave as before; a caller below `0.52`
that sends one is refused `invalid_request`.

## Praxis pages on `/v1` (contract `0.49`)

`GET /v1/praxis` (capability `praxis`) lists the practices the owner's writing
has surfaced in `04-Praxis`, and `GET /v1/praxis/{praxis_id}` reads one with
its body (`markdown`). Send `X-Creek-Tier-Ceiling` as on `/v1/reflections`: a
page is served only when its own tier stamp and every source fragment are
within it. The listing simply leaves the rest out; an id that is missing,
ambiguous or above the ceiling is the same `403 privacy_refused`, so never
read that as "deleted". Each page names its `cadence` (`Daily`, `Seasonal`,
`Situational` — the folder), `praxis_type`, lifecycle `status`, `sources`
(`fragment_id`, `title`, and `external_id` when the source is a journal entry
you upserted, so you can link back to your own entry; `null` otherwise) and
`derivation: {potential, cadence}`. Show `keyword` honestly — "found by
keyword matching, not by the model" — for pages written before Creek stamped
model-derived pages; `keyword_derived` counts them. At most 100 pages, no
pagination. A caller below `0.49` is neither told about nor served the routes.

## No keyword classifier anywhere (contract `0.48`)

Nothing on `/v1` moves: `POST /v1/classifications` has taken `method: "llm"`
only since `0.42`. Over MCP, `creek.classify` now defaults `method` to `llm`
and refuses `rules` (`unknown method 'rules'; supported: llm`, nothing
written) — drop any `rules` you send. `creek.classify.entry` may still report
a legacy `classification_method: rules` on an older vault; render it as
"classified before the model-only pipeline", not as a live method.

## Model-named links, no `temporal` (contract `0.47`)

`temporal` is gone from `LinkMethod`: it wrote nothing. A body naming it is
`422 invalid_request` at every served minor, and `linked:temporal` is no
longer a `PipelineStage`, so the status totals hold six stages; drop both from
anything you send or render. `threads` joins on embedding similarity only and
is `503 inference_unavailable` when the pass has no vector at all. Eddy and
thread pages are named by a model (the writer's relayed key first on `/v1`);
INTIMATE members are never shown to a non-local model. A page no model could
name keeps a placeholder title tagged `needs-name`, its membership written,
and is counted in `LinkResponse.names_pending` from `0.47`; non-zero reads
the stage `partial`. Show it as "named later", not as a failure.

## Links on the writer's key (contract `0.46`)

`POST /v1/links` accepts `X-Creek-Provider` and `X-Creek-Provider-Key` from
`0.46`. On a managed vault with no shared pool, the `embeddings`, `eddies` and
`threads` stages embed on the writer's own OpenAI key; an Anthropic key embeds
nothing, so check `embedding_request_key_providers` on `GET /v1/capabilities`
before relaying one. INTIMATE fragments are never sent and are counted in the
result's `intimate_skipped`. A refused key is `424 request_key_rejected` on a
synchronous stage and `failure_code: "request_key_rejected"` on the job:
replace the key. With no usable key and no pool, the stage still fails
`inference_unavailable`. A caller below `0.46` has the headers ignored.

## Voice profiles on `/v1` (contract `0.45`)

`POST /v1/voice-profiles` (capability `voice-profiles`) takes no body and
answers `202` with a job handle. The job rebuilds the owner's voice profiles
under `07-Voice/` and register samples under `07-Voice/Register-Samples/`,
removing samples whose fragment left the corpus, at your declared ceiling;
an `intimate` fragment never becomes a sample. Poll `GET /v1/jobs/{job_id}`:
a succeeded job's `result` is `VoiceProfilesResponse` — `profiles`,
`samples_written`, `samples_removed`, counts only. A failed job's
`failure_code` is `busy` when another writer held the vault (resubmit) and
`null` otherwise. A second pass while your first still runs is `503
unavailable`. From `0.50` (#2161) a model judges the pass — which passages a
register keeps, and each profile's metaphor families and rhetorical moves —
and the route accepts the writer's relayed key (`X-Creek-Provider` /
`X-Creek-Provider-Key`), asked before the vault's own model; INTIMATE content
never reaches it. A pass no model could judge still writes each profile's
measurements and fails `inference_unavailable`; a failed model call fails with
`failure_code: null` (resubmit); a refused key fails `request_key_rejected`.
A caller below `0.50` has the headers ignored. From `0.62` a voice job is a `jobs`
row of `GET /v1/pipeline/status`. A caller below `0.45` cannot reach the route.

## A praxis page's folder is the model's (contract `0.44`)

A `04-Praxis` page is typed and filed from the model's `praxis.type` answer:
`habit` under `Daily/`, `commitment` under `Seasonal/`, `insight` under
`Situational/`. No keyword in the source body decides it. An `explicit`
fragment the model gave no type gets no page; the pass counts it as an error,
so the job result's `complete` is `false` and `praxis_scanned` reads
`partial`. No wire shape moves.

## Praxis is the model's verdict (contract `0.43`)

A fragment is `praxis_potential: explicit`, and gets a `04-Praxis` page, only
when the model's classification says so. No keyword table runs after the
model, so `praxis_marked` on a `ClassificationResponse` counts the model's
raises and nothing else, and the `praxis_scanned` stage of `GET
/v1/pipeline/status` names that verdict plus the page post-pass. No wire
shape moves.

## Classification is model-only (contract `0.42`)

`POST /v1/classifications` runs the model or nothing. Its one method is `llm`,
`method` is required, and every accepted request answers `202` with a job
handle; the `ClassificationResponse` in
[`examples/pipeline/success.json`](examples/pipeline/success.json) is what
`GET /v1/jobs/{job_id}` carries as `result` once the job succeeds. A body
naming `rules`, or naming no method, is refused `422 invalid_request` at every
served minor, `0.41` and earlier included, and nothing is written. A job with
no model to run fails with `failure_code: "inference_unavailable"`; a model
call that fails for one fragment writes no verdict for it, and the result's
`complete` is `false`.

## Optional agent MCP discovery

Contract `0.24` publishes `agent_mcp` on authenticated capability discovery.
The object carries exactly `resource` and `authorization_server`, verbatim
HTTPS identifiers of at most 2048 characters; `resource` ends in `/mcp`.
`null` means this allocation cannot currently serve OAuth agents. It says
nothing about the availability of its ordinary vault features.

The files under `discovery/` demonstrate both states with `vault.available:
true`. They are generated and hashed by the same manifest, outside the fixed
capability/state matrix. The standalone shape is
[`AgentMcpDiscovery.schema.json`](schemas/AgentMcpDiscovery.schema.json).
Earlier declared minors omit the field. An unversioned handshake can discover
it while subsequent content requests retain their existing supported minor.

## The two axes of the example matrix

**Capabilities**: `capabilities`, `journal-upsert`, `reflections`,
`wheel`, `upload`, `drive-connector`, `pipeline`, `voice-drafts`,
`journal-withdraw`, `letters`, `agent-activity`, `reading-recommendations`,
`export` — read directly off the `Capability` enum, so this
directory's subdirectory names can never name a different set of capabilities
than the server actually advertises through `GET /v1/capabilities`.

`upload` is published at contract `0.8.0` (#1524) and is the one capability
whose advertisement depends on the caller: a client declaring a minor below
`0.8` is not shown it and is refused `POST /v1/uploads` with
`incompatible_version`. Both halves read `CAPABILITY_SINCE_MINOR`. The fixtures
here document the *current* contract, so this directory is present for every
consumer regardless of what it pins.

### Optional fields, and why `success` and `empty` differ in shape

`examples/reflections/success.json` carries `related_praxis` and
`related_eddies`; `examples/reflections/empty.json` does not. That is not an
oversight in the fixtures — it is the contract. Both fields are **optional** at
`0.9.0` (#873), and the route omits the key entirely rather than emitting an
empty list, so a consumer written against `0.8` sees an unchanged response
whenever nothing qualified. Write your parser against the `success` shape and
your default against the `empty` one.

The absence is also deliberately *ambiguous*: "this vault has no eddies" and
"the eddies this entry belongs to were compiled from fragments above your
ceiling and were withheld" are indistinguishable to a caller, because telling
them apart would be a one-bit oracle over the compiled layer.

**States** (seven), in the order a consumer meets them:

| State | Meaning | Response is |
|---|---|---|
| `success` | The canonical happy response | 200, the capability's own model |
| `empty` | The legitimately-empty answer — **never an error** | 200 |
| `refusal` | An above-ceiling / unresolvable vault-object refusal | 403, `ErrorEnvelope` |
| `care-escalation` | The acute-distress guard fired | 200, `CareEscalationResponse` (reflections only — see below) |
| `malformed-input` | The request does not satisfy the published schema | 422, `ErrorEnvelope` |
| `incompatible-version` | The requested contract minor is not served here | 409, `ErrorEnvelope` |
| `unavailable-service` | The vault is absent or unreadable | 503, `ErrorEnvelope` |

## Reading a fixture as a client engineer

1. Look up your capability's directory under `examples/`.
2. Pick the state you're building a handler for.
3. Read `manifest.json`'s matching entry for the `model` name that governs
   that cell, and validate the fixture against
   `schemas/<model>.schema.json`.
4. If you land on `capabilities/care-escalation.json`,
   `journal-upsert/care-escalation.json`, or `wheel/care-escalation.json`,
   you have found one of the four `NotApplicableExample` cells — see
   below. Do not write a handler for a care-escalation response on any
   capability except `reflections`; the server can never emit one.

## Why four cells are `NotApplicableExample`

The acute-distress care guard runs only inside `reflect_tool`. `capabilities`,
`journal-upsert`, `wheel` and `upload` therefore have **no reachable
care-escalation response shape at all** — not "rare," structurally
impossible. Those four cells hold an explicit, schema-validated
`NotApplicableExample` (`{"unreachable": true, "reason": "..."}`) rather than
either a fabricated response (which would document a shape the server can
never send) or an absent file (which would read as "undocumented" rather
than "cannot happen"). If you are generating client code from this matrix
mechanically, treat `NotApplicableExample` as "skip — this branch does not
exist," not as a normal response variant to handle.

## JSON key order is *not* the contract's ordering guarantee

Every file here is serialised with `sort_keys=True`, because byte-determinism
is what makes the `sha256` manifest and the regeneration test meaningful. So
`examples/wheel/success.json` lists `F1`, `F10`, `F2`, `F3`… — alphabetical,
not canonical. **Do not read that as the frequency order.**

The wheel's deterministic ordering is pinned in the two places that are
actually normative: `WheelFrequencies` declares ten separate fields in the
canonical `F1`…`F10` order of
`creek.generate.indexes.CANONICAL_FREQUENCY_NAMES`, and
`schemas/WheelFrequencies.schema.json`'s `required` array reproduces that
order. JSON objects are unordered by specification, so a client must key the
ten frequencies by name — never by position in the serialised example.

## Integrity: pin the manifest hash, not the files

`manifest.json` records the `contract_version`, the `ontology_version`, and
a `sha256` for every other generated file in this directory, sorted by
path. Adepthood's recommended integration is:

1. Vendor this directory into the Adepthood repository by copy, fetched from
   a `raw.githubusercontent.com` URL pinned to a specific commit sha (not a
   branch).
2. Pin `manifest.json`'s own bytes — or its hash — in Adepthood's CI, and
   fail the build if a re-fetch produces a different manifest without a
   corresponding, reviewed update on the Adepthood side.
3. At runtime, a stale vendored copy is not silently wrong: `/v1` refuses a
   contract-minor mismatch with `409 incompatible_version` (see the ADR's
   [Versioning](../../decisions/2026-07-31-adepthood-http-application-api.md#versioning)
   section), so drift surfaces as a loud, typed error rather than a shape
   mismatch discovered in production.

This is copy-and-pin, not a package. Nothing mechanically stops a vendored
copy from drifting between fetches beyond the manifest-hash check described
above; Creek-side, CI enforces that the bundle can never itself drift from
the models that generate it. Publishing this directory as a GitHub Release
asset (the existing rolling `knowledge-graph` release is the precedent) is
the natural next step and is deliberately not done as part of this bundle's
first publication.

## Version overlap policy (R2-5)

Owner decision **R2-5** (adepthood
`prompts/claude-comms/2026-10-27-release-decisions.md`): *Creek supports the
pinned contract version and the one before; Adepthood moves its pin only
after every vault reports the new version.* Compatibility is negotiated at
**minor** granularity, so "version" here means `major.minor` — a patch bump
is invisible to the consumer.

1. **Creek serves its current minor and the previous minor, at least.** A
   vault whose `contract_version` is `0.N.x` lists both `0.N` and `0.(N-1)`
   in the handshake's `supported_contract_minors`. This is a floor, not the
   current breadth: in practice the window only widens, and today it still
   holds every minor back to `0.2`. R2-5 does not authorize pruning it;
   dropping a minor remains a deliberate breaking change.
2. **Adepthood advances its pin only after every vault reports the new
   minor.** "Every vault" means every managed vault and every self-hosted
   vault on the rollout list, each reporting a `contract_version` /
   `supported_contract_minors` that includes the new minor. The check that
   enforces this (a CI or ops gate over the fleet's handshakes) belongs in
   Adepthood, not here.
3. **The order of a bump is fixed.** Creek ships minor N while still serving
   N-1; the fleet converges on the new image (#1869, rolled out per #1888);
   only then does Adepthood move its pin from N-1 to N. Adepthood never pins
   a minor that its oldest vault does not serve.
4. **A vault that has not converged keeps working.** Until the pin moves,
   Adepthood sends N-1, which both the old and the new vault images serve, so
   a lagging vault answers exactly as before. Nothing breaks during the
   window; a client pinned to a minor the vault does not list gets a typed
   `409 incompatible_version`, never a silently mismatched shape.
5. **The ADR's compatibility sentence predates negotiation.** The
   [Versioning](../../decisions/2026-07-31-adepthood-http-application-api.md#versioning)
   section of `2026-07-31-adepthood-http-application-api.md` still states
   an exact-minor match (`client_minor == server_minor`). That was written
   before `supported_contract_minors` existed; the server now accepts any
   minor in that set. The accepted ADR is left as written and this section
   is the current policy.

`test_the_immediately_previous_minor_is_always_served` in
`creek-tools/tests/test_adepthood_contract_models.py` guards point 1. It
derives the previous minor from `CONTRACT_VERSION` rather than naming it, so
it cannot go stale at a bump.

## Security invariants held across every fixture in this bundle

- No fixture contains a real journal body, a credential, or a token.
- No fixture contains `"tier": "intimate"` or `"routed_tier": "intimate"`
  anywhere. On every ceiling-governed position this is not merely a
  convention: `WireTierCeiling` has exactly two members (`open`,
  `personal`), so `intimate` is not a constructible value there at all.
- The one position where `intimate` *is* constructible is the owner's export
  (`GET /v1/export`, contract `0.27`, `ExportTier`): it is not
  ceiling-governed and is served only to the vault's sole configured
  consumer, the owner taking their own content back. Its
  `examples/export/success.json` deliberately shows a `personal` fragment,
  so the sweep above still holds over every file here.
- Every `examples/*/refusal.json` fixture is the **intimate example** for
  its capability: the closest this bundle comes to showing you above-ceiling
  content is showing you the refusal it produces instead. That is the point
  of publishing them, not an accident of the state axis's naming.
- Every payload is built from the runtime constants it documents
  (`CONTRACT_VERSION`, `ONTOLOGY_VERSION`, `CANONICAL_FREQUENCY_NAMES`,
  `CARE_SIGNAL`, `ERROR_MESSAGES`) rather than from hand-copied duplicates,
  so this bundle cannot describe a server that does not exist.

## Regenerating this bundle

This directory is written by `write_bundle()` in
`creek_mcp/api/bundle.py`, called against the repository's `docs/contracts/`
path. Regenerate it whenever a model in `creek_mcp/api/models.py` or a
fixture payload in `creek_mcp/api/bundle.py` changes; the committed
round-trip test will fail the build until you do. This README is excluded
from that generation and from the round-trip check — edit it directly.
