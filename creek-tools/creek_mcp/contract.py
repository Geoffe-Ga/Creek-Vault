"""Versioned identifiers for the Adepthood ↔ Creek MCP contract (#749 / #750).

These constants are the runtime source of the version strings published in
``docs/decisions/2026-06-30-adepthood-creek-mcp-contract.md`` and surfaced by
:func:`creek_mcp.tools.handshake.handshake_tool` so a connecting client can
negotiate compatibility before any read or write.

Bump :data:`CONTRACT_VERSION` when the tool surface or its semantics change;
bump :data:`ONTOLOGY_VERSION` when the shared classification vocabulary changes
on **either** of its two axes — the ten APTITUDE frequencies (ontology prompt
§6.1) or the Archetypal Wavelength phases and Modes (§7). They are separate
axes classified independently, not three names for one list, and the version
string covers both: a client that renegotiated only on a frequency change would
miss a Mode or phase revision it also has to interpret. It is dated to the last
canonical change — the frequency naming decision,
``docs/decisions/2026-05-23-frequency-naming.md``.
"""

from __future__ import annotations

from typing import Final

CONTRACT_VERSION: Final[str] = "0.69.0"
"""Semantic version of the Adepthood ↔ Creek MCP contract (draft).

0.69.0 (#2631), additive: ``creek.purge.*`` says where an erased note is still
named. The owner keeps past state, lint and review reports, so a scoped purge now
leaves them byte for byte as they are and lists the places in ``report_mentions``:
each report's vault path and its line numbers (``14,32,40-52``), never the words.
``reports_unread`` lists the reports it could not read in full. No ``/v1`` route,
wire model, status or error code moves, and a ``/v1`` journal withdrawal still
takes the entry's id out of those reports. ``0.68`` stays served.

0.68.0 (#2611, #2607), additive: two answers stop leaving something out. A folder
row on ``GET /v1/pipeline/status`` may carry ``command_line_only``
(``no_remote_command``, ``above_remote_ceiling`` or ``needs_whole_source``): only
a ``creek`` command on the vault's own machine fills that folder, so on a managed
vault it stays empty. ``POST /v1/stand-ins/reset`` gains the category
``voice-profiles``: the keyword voice profiles in ``07-Voice``. A caller below
``0.68`` is sent neither, and its reset leaves those profiles where they are.
``0.67`` stays served.

0.67.0 (#2531, #2530), additive: a letter is read beside the owner's past notes
and the caller's course. ``LetterRequest`` takes ``course`` (at most 80 pieces,
each about one frequency and perhaps one phase), ``journal_external_id`` and
``care``. ``LetterResponse`` may carry ``past_notes``: every past note the letter
was shown, so a caller can remove the letter with one of its own pages. Purging a
fragment also erases the letters that were shown it. A caller below ``0.67`` that
sends a new request field is refused ``invalid_request`` and is sent no
``past_notes``; its letters are read beside none. ``0.66`` stays served.

0.66.0 (#2392), additive: ``POST /v1/completion-checks`` (capability
``completion-checks``) reads one entry and up to 60 habits and practices the
caller tracks, and answers which of them the writer says they did. Each hit
names the caller's ``index`` and a verbatim ``quote``, with ``amount``, ``unit``
and ``when`` as the writer stated them. A model decides or the check is refused.
The vault reads no fragment and stores nothing from the request. A writer's
request key is used as on a reflection. A caller below ``0.66`` is not told of
the capability, and ``0.65`` stays served.

0.65.0 (#2430), additive: a ``creek.report`` that wrote no file says why.
``nothing_written`` is the fixed sentence ``creek report`` prints for that report
type, present only when ``report_paths`` is empty. It names no note, id or path.
No ``/v1`` route, wire model, status or error code moves. ``0.64`` stays served.

0.64.0 (#2366, #1606, #1748): three MCP results move. ``creek.purge.*`` gains the
integer ``pair_notes_erased``: a paradox or synchronicity note is written from
two fragments, so erasing either erases it. ``creek.classify`` gains the integer
``withheld_above_ceiling``: fragments recorded above the caller's ceiling that
an off-device model was not shown, left for a pass that may. Its ``errors`` now
holds one fixed sentence per file, never a path or an id. Over the network
``creek.classify`` and ``creek.link`` are refused while a whole-vault pass is
running. No ``/v1`` route, wire model, status or error code moves; a
``/v1/classifications`` job is held to its declared ceiling the same way and
reports ``complete: false`` when it withheld anything. ``0.63`` stays served.

0.63.0 (#2288), additive: a reflection says which past notes it draws on.
``ReflectionRequest`` takes an optional ``journal_external_id`` beside
``content``, the caller's own id for the entry, so the vault does not read an
entry beside itself and uses the labels and privacy level it saved for it. An id
that names nothing, or an entry above the ceiling, is ignored without a sign.
``ReflectionNote`` may carry ``past_note`` (``fragment_id``, ``title``,
``written_on``, ``relation``, ``quote``), and ``ReflectionResponse`` may carry
``past_notes_unavailable: true`` when the lookup could not run. A caller below
``0.63`` that sends the id is refused ``invalid_request`` and is sent neither
field. No route, status or error code is added, and ``0.62`` stays served.

0.62.0 (#1854, #2359), additive: two ``/v1`` answers stop leaving a caller
guessing. ``DELETE /v1/voice-drafts/{external_id}`` is idempotent: an empty slot
answers the same ``200`` body with ``action: "deleted"`` that a delete does, once
the draft's index row, cached vectors and ledger rows are read back as gone, so
a withdrawal whose acknowledgement was lost can be retried until it is
confirmed. An above-ceiling draft is still ``privacy_refused`` and untouched, and
a purge that cannot be verified is ``503 temporarily_unavailable``. ``GET
/v1/pipeline/status`` lists the caller's voice jobs in ``jobs`` with ``kind`` and
``method`` ``"voice"``. A caller below ``0.62`` is refused an empty slot and is
not sent voice jobs, as before. No route, status or error code is added, and
``0.61`` stays served.

0.61.0 (#1921), additive: ``ClassificationResponse``, read inside
``JobStatusResponse.result``, gains ``split_route``: ``true`` when the pass sent
a fragment to a route other than the one ``inference_source`` names. A stage
that may not see INTIMATE content (the pool, a cloud key, a writer's key) has
its INTIMATE fragments sent to the vault's own model, so one pass could use two
routes and name one. ``false`` means it did not. The key is withheld from a
caller below ``0.61`` and absent on a job recorded before it. The MCP tool
``creek.classify`` reports it too. No route, status or error code moves, and
``0.60`` stays served.

0.60.0 (#1511, #1923), additive: two MCP results say what they used to leave
out. ``creek.report`` with ``report_type="decisions"`` gains ``withheld``, how
many fragments the unconditional intimate screen refused, and ``notice``, the
fixed sentence the CLI prints, present only when that is not zero; both are
counts-only, and zero below ``ceiling=intimate``. ``creek.reflect`` gains
``grounding_dropped``, present only when retrieved snippets were dropped to
fit the prompt cap, and on both surfaces a dropped neighbour no longer selects
a ``related_praxis``, ``related_eddies`` or ``related_threads`` entry.
``GET /v1/capabilities`` serves ``inference_pool: true`` only when the vault's
own ``generation`` route is the pool, which is what its published description
says; a vault with a pool pinned but another route used to serve ``true`` and
then answer another ``inference_source``. No ``/v1`` route, wire field, status
or error code moves. ``0.59`` stays served.

0.59.0 (#2129), additive: ``POST /v1/uploads`` no longer refuses an upload
that meets the vault content-mutation lock held (a classify or link pass,
another writer). It tries the lock without waiting and, when it is held,
answers ``202`` with the new ``UploadStagedResponse`` (``status: "staged"``,
``tier_ceiling``, ``external_id``, ``job_id``) and ingests the upload when the
lock frees, through the code path a synchronous upload takes. The ``202`` body
is published as ``UploadAcceptedResponse``, the ``manifest`` and ``staged``
bodies told apart by ``status``. Every gate decided before the lock (shape,
tier ceiling, size caps) is still answered at once and nothing it refuses is
staged; the gates decided under the lock run when the upload does.
``GET /v1/jobs/{job_id}`` serves a staged upload's outcome: ``result`` is the
``UploadResponse`` (or ``UploadManifestResponse``) the route would have
answered, and a refusal ends the job ``failed`` with one of five new
``JobFailureCode`` members — ``privacy_refused``, ``document_exists``,
``unsupported_source``, ``invalid_request``, ``purged`` — or ``null`` for a
server fault. ``purged`` means the document was erased before the upload ran:
a purge erases a document's queued copies with it.
Uploads of one ``external_id`` land in the order they were sent: a write of an
id whose earlier upload is still staged is staged behind it (refused ``503
temporarily_unavailable`` below 0.59, and on ``creek.upload``), and a bundle
member with such an id is answered ``deferred``. At most 100 uploads and
100 MiB wait at once; past either, the upload is answered ``503
temporarily_unavailable`` as before. A staged upload cut off by a restart is
re-queued when the vault starts, as every ``/v1`` job is since 0.56. A caller
declaring ``0.58`` or earlier is answered exactly as before; ``0.58`` stays
served.

0.58.0 (#2309), additive: an eighteenth capability, ``upload-bundle``,
publishes ``POST /v1/upload-bundles`` (``UploadBundleRequest``: a base64 ZIP
under the upload's 10 MiB decoded cap, a required ``tier``, an optional
``timestamp`` and 1 to 500 ``members`` of ``{path, external_id}``, no path or
id repeated; ``UploadBundleResponse``: ``status``, ``tier_ceiling`` and one
``{path, external_id, outcome, fragment_id?, affected_fragment_ids?, code?}``
row per member in declared order). The ZIP's file entries must be exactly the
declared paths, else ``422 invalid_request`` with nothing written, as is an
unreadable or unsafe ZIP. Each member runs the code path a lone
``POST /v1/uploads`` of ``{filename: basename(path), external_id, tier}``
takes — same gates, staged path, ledger, receipt and audit entry — so a
re-sent member answers ``unchanged`` or ``updated`` under its first
``fragment_id``; a member that would leave the single-document path (an
export archive, a loose export ``.json``, a Substack manifest or subscriber
list, an unsupported extension) is ``refused`` with the code the lone upload
would answer (``unsupported_source``), alone. Members run in order under one
content-mutation lock hold (busy: ``503 temporarily_unavailable``, nothing
written) and a 45-second soft budget read between members; members not
started when it is spent are ``deferred``, nothing of them written. The
bundle is never ingested as a directory, so nothing outside its members is
tombed. ``0.57`` stays served; a caller below ``0.58`` is neither told about
nor served the route.

0.57.0 (#2308), additive: ``POST /v1/uploads`` takes an optional
``if_exists`` (``UploadIfExists``: ``replace``, the default and today's
behaviour, or ``refuse``). With ``refuse``, a single document whose
``external_id`` already holds different bytes — or a ledger record whose
staged bytes are gone — is refused under the content-mutation lock with the
new ``409 document_exists`` (terminal, content-free), audited, and nothing is
written; ``created`` and ``unchanged`` are answered as before. The check runs
below the write-ceiling gate, the #970 overwrite gate and the
one-id-one-extension rule. An archive, a loose export ``.json`` and a
Substack manifest never replace, so there it is accepted and changes nothing.
A request with no ``if_exists`` is served exactly as before; a caller below
``0.57`` that sends one is refused ``invalid_request`` and is never served the
code. ``0.56`` stays served.

0.56.0 (#2203), additive: a ``/v1`` job (classification, link or voice) cut
off by a process restart, a deploy or a Machine stop is re-queued when the
vault next starts and runs to a terminal state, continuing from the work it
had finished; it is no longer recorded ``failed`` by the first poll after the
restart. A poll that arrives before the resume has re-queued it reads
``queued``. ``JobFailureCode`` gains ``interrupted``: a job cut off again
after its last allowed resume is given up with it. A caller declaring
``0.55`` or earlier is served ``failure_code: null`` for that job; ``0.55``
stays served.

0.55.0 (#2192), additive: ``POST /v1/links`` with ``eddies`` or ``threads``
answers ``202`` with a durable job handle, as ``embeddings`` does, and the
stage runs detached under the managed-vault CPU pacer, consulted per
similarity block of the eddies clustering, per row of the threads pair scan
and between member-rewrite batches. It shares the one-active-pass-per-consumer
admission (``503 unavailable``). ``GET /v1/jobs/{job_id}`` serves the
``LinkResponse`` the synchronous route returned, unchanged, and a refusal ends
the job ``failed`` with the codes an ``embeddings`` job uses. No wire model,
status or error code moves. A caller declaring ``0.54`` or earlier is served
both stages synchronously with ``200``, exactly as before; ``0.54`` stays
served.

0.54.0 (#2213), additive: operator grants. An agent access token whose
``client_id`` is ``operator-grant:<id>`` (the id ``[A-Za-z0-9_-]{1,64}``) is
accepted only with a ``reason`` claim from a closed set
(``owner_requested_support``, ``security_incident``, ``owner_data_recovery``),
a lifetime ``exp - iat`` of at most 24 hours, a ``scope`` of exactly
``vault:read``, and a revocation check configured on the vault; anything less
is refused like any bad token, and no static consumer may be configured under
the prefix. Every call under a grant is audited under its ``client_id``, and
its access-log rows carry ``operator_reason`` (``AccessLogOperatorReason``),
a key present only on such rows, so every other row is byte-identical to
0.53. ``0.53`` stays served.

0.53.0 (#2210), additive: a seventeenth capability, ``access-log``, publishes
``GET /v1/access-log?after=&limit=`` (``AccessLogQuery``; ``AccessLogResponse``:
``status``, ``rows`` and ``head``). Every MCP audit entry is mirrored, in the
same locked section, by one row of a second, content-free log
(``00-Creek-Meta/audit/access.jsonl``) holding only ``seq``, ``at``,
``consumer``, ``tool``, ``outcome``, ``returns_content``, ``on_behalf_of``
and ``prev``, the SHA-256 of the previous row's canonical JSON; ``head`` is
``{seq, hash}`` of the last row. The route answers only the vault's sole
configured consumer (``privacy_refused`` otherwise) and writes nothing. Every
route that declares a contract minor reads an optional
``X-Creek-On-Behalf-Of`` header (``^[A-Za-z0-9_-]{1,128}$``, else
``invalid_request`` before dispatch) and records it on the request's rows,
never interpreting it. ``0.52`` stays served; a caller below ``0.53`` is
neither told about nor served the route, and has the header ignored.

0.52.0 (#2233), additive: a journal entry's writes and withdrawals may carry a
per-entry ``revision``. ``JournalUpsertRequest`` gains an optional ``revision``
(a JSON integer, 1 to 2**53 - 1) and ``DELETE /v1/journal-entries/{external_id}``
takes the same as its ``revision`` query parameter (``JournalWithdrawQuery``).
A revisioned withdrawal keeps a durable, content-free tombstone per consumer
and entry that outlives the purge, and a revisioned write at or below that
tombstone, or at or below the last revision applied, is refused under the
journal mutation lock with the new ``409 stale_revision`` (terminal), nothing
written. The handshake carries ``journal_revisions: true``. A request with no
revision is served exactly as before; a caller below ``0.52`` that sends one is
refused ``invalid_request`` and is told about neither. ``0.51`` stays served.

0.51.0 (#2163), additive: a sixteenth capability, ``stand-in-reset``,
publishes ``POST /v1/stand-ins/reset`` (``StandInResetRequest`` with a
required ``dry_run``; ``StandInResetResponse``: one ``{category, cleared,
unverified}`` count per category, nothing else). It clears what the removed
keyword and rules stand-ins wrote (epic #2155) — ``rules`` classifications,
keyword praxis pages, decisions and paradoxes, unstamped voice notes and
register samples — and only lists what it cannot prove a stand-in wrote. It
holds the content-mutation lock (``temporarily_unavailable`` when another
writer holds it) and answers only the vault's sole configured consumer
(``privacy_refused`` otherwise). ``0.50`` stays served; a caller below
``0.51`` is neither told about nor served the route.

0.50.0 (#2161), additive: the voice pass is judged by a model (epic #2155).
Which passages a register keeps under ``07-Voice/Register-Samples/``, and the
metaphor families and rhetorical moves a profile lists, come from the
writer's relayed key (``X-Creek-Provider`` / ``X-Creek-Provider-Key``, which
``POST /v1/voice-profiles`` now accepts) or the vault's own
``classification`` routes; the hand-weighted ranking and keyword families
are deleted. Each passage's own tier is asked of the router chokepoint before
a prompt is built. A job no model could judge still writes each profile's
measurements and prunes stale samples, then fails ``inference_unavailable``;
a failed call fails it with no code; a refused key fails it
``request_key_rejected``. ``0.49`` stays served; a caller below ``0.50`` has
the key headers ignored on this route, as before.

0.49.0 (#2184), additive: a fifteenth capability, ``praxis``, publishes ``GET
/v1/praxis`` (``PraxisListResponse``: the ``04-Praxis`` pages the caller's
ceiling admits, at most 100, by cadence then title, plus ``keyword_derived``)
and ``GET /v1/praxis/{praxis_id}`` (``PraxisPageResponse``: one page and its
body). Both adapt :mod:`creek_mcp.praxis_pages`, the admission
``creek.praxis.read`` (#2183) uses: a page is served only when its own
``privacy_tier`` stamp and every ``derived_from`` fragment are within the
ceiling. A missing, ambiguous, opaque or above-ceiling id is the same
``privacy_refused``. Each page carries ``derivation: {potential, cadence}``
(``model`` | ``keyword``) and its sources' ``fragment_id``, ``title`` and,
for an entry the caller upserted, ``external_id``. ``0.48`` stays served; a
caller below ``0.49`` is neither told about nor served the routes.

0.48.0 (#2157), **breaking for one MCP argument**: the keyword classifier is
deleted everywhere (epic #2155). ``creek.classify`` defaults ``method`` to
``llm`` and accepts only ``llm``; ``method="rules"`` is refused
``unknown method 'rules'; supported: llm`` with nothing written or audited,
where it used to run the keyword ``RuleClassifier``. ``creek.classify.entry``
still reports a legacy ``classification_method: rules`` an older vault may
carry. No ``/v1`` route, wire model, status or error code moves (``/v1`` has
been model-only since 0.42); ``0.47`` stays served.

0.47.0 (#2159), **breaking**: every link stage either writes a model-backed
result or refuses (epic #2155). The ``temporal`` stage is deleted: it scored
pairs in a time window by a hand-weighted label score and returned a count,
writing nothing. ``LinkMethod`` loses ``temporal``, so a ``POST /v1/links``
body naming it is refused ``422 invalid_request`` at every served minor, and
``PipelineStage`` loses ``linked:temporal``: no status row is ever served for
it, and a stage-log line an older server wrote for it is skipped on read.
Threads join on embedding similarity only — the frequency-label gate and the
frequency-only mode a vault with no vectors fell back to are gone — and a
``threads`` pass with no vector at all is ``503 inference_unavailable``. Eddy
and thread pages are named by a model from member excerpts, each member's tier
asked of the chokepoint first, so an INTIMATE member never reaches a provider
that is not intimate-eligible; the TF-IDF title scoring is deleted. A cluster
no model could name keeps a structural placeholder (source and date span),
tagged ``needs-name``, with its membership written, and is counted in the new
optional ``LinkResponse.names_pending`` (and ``creek.link``'s result); a
non-zero count records the stage ``partial``. On ``POST /v1/links`` the
writer's relayed key (0.46) names clusters too. A caller declaring ``0.46`` or
earlier is served the body without ``names_pending``; ``0.46`` stays served.

0.46.0 (#2154): ``POST /v1/links`` accepts the writer's relayed provider key
(``X-Creek-Provider`` / ``X-Creek-Provider-Key``), so a managed vault links by
meaning before the shared pool is live. The embedding stages (``embeddings``,
``eddies``, ``threads``) resolve their route in order: the attested pool, then
the relayed key's vendor embeddings API — OpenAI's ``text-embedding-3-small``;
Anthropic publishes none — else ``inference_unavailable``. The key is held in
memory for the request or job only, never logged, persisted or echoed, and is
spent on OPEN and PERSONAL titles only: INTIMATE fragments are never sent,
and ``LinkResponse`` gains ``intimate_skipped`` counting them. A key its
vendor refuses is ``424 request_key_rejected`` on a synchronous stage and
``failure_code: "request_key_rejected"`` on the job. Cached vectors are tagged
``request_key:openai`` plus the model id, so a later move to the pool
re-embeds. The handshake gains ``embedding_request_key_providers``
(``["openai"]`` on a managed vault). A caller declaring ``0.45`` or earlier has
the headers ignored on this route and is served neither new field; ``0.45``
stays served.

0.45.0 (#2153): a fourteenth ``/v1`` capability, ``voice-profiles``.
``POST /v1/voice-profiles`` takes no body and answers ``202`` with a durable
job handle; the job runs the two halves ``creek report --type voice`` runs —
the per-register profiles under ``07-Voice/`` and the ranked register samples
under ``07-Voice/Register-Samples/``, pruning the copies whose fragment left
the corpus — at the caller's ceiling, with the collector's intimate gate on.
``GET /v1/jobs/{job_id}`` serves its result as the new counts-only
``VoiceProfilesResponse`` (``profiles``, ``samples_written``,
``samples_removed``); it shares the one-active-job admission (``503
unavailable``) and the content-mutation lock (``failure_code: "busy"``) with
classification and linking. The pass calls no model yet, so the route
publishes no request-key headers; exemplar ranking and the metaphor and
rhetoric sections are still the keyword heuristics #2161 replaces. A voice job
is not listed in ``GET /v1/pipeline/status``. ``0.44`` stays served, and a
caller below ``0.45`` is neither told about nor served the route.

0.44.0 (#2186): the model, not keywords, decides a praxis page's type and
folder. The classification answer's ``praxis`` section gains ``type``
(``habit`` | ``commitment`` | ``insight``), and the ``04-Praxis`` post-pass
of ``POST /v1/classifications`` (and ``creek.classify``) files a page under
``Daily``, ``Seasonal`` or ``Situational`` from that answer alone; the
keyword map that read "daily"/"morning" or "commit"/"vow" off the body is
deleted. An ``explicit`` fragment the model gave no type gets no page: the
pass records one error for it, so the result's ``complete`` is ``false`` and
the ``praxis_scanned`` stage reads ``partial`` until a later pass gets a type.
No route, wire model field, status or error code moves; ``0.43`` stays served.

0.43.0 (#2158): praxis potential is the model's verdict or nothing (epic
#2155). An ``llm`` pass over ``POST /v1/classifications`` (and
``creek.classify``) no longer runs the keyword signal table after the model:
a fragment is ``explicit`` — and so gets a ``04-Praxis`` page — only when the
model's answer says so, never because its body holds a task checkbox or two
first-person commitments. ``praxis_marked`` therefore counts the model's
raises only, measured from the fragment as loaded; it used to count only what
the keyword table added on top. The ``praxis_scanned`` stage on ``GET
/v1/pipeline/status`` names the same model verdict plus the page post-pass.
The vault's ``audience`` axis is likewise the model's (a ``voice.audience``
answer) and is left unset with no model; it is not on the wire. No route,
wire model field, status or error code moves; ``0.42`` stays served, and a
caller declaring it is served the same bodies, now meaning the same
model-only counts.

0.42.0 (#2156), **breaking**: classification is model-only (epic #2155: "I'd
rather fail than pass on keywords and rules"). ``POST /v1/classifications``
no longer runs a keyword pass: ``ClassificationMethod`` loses ``rules``,
``ClassificationRequest.method`` loses its ``rules`` default and is required,
and the route's only success is ``202`` with a job handle. A body naming
``rules``, or naming no method, is refused ``422 invalid_request`` at every
served minor — a code every vocabulary already holds — and nothing is
written; this is the one change in the window that is not byte-identical for
an older minor, taken on purpose rather than by narrowing the window. An
``llm`` job sends every eligible fragment to the model: the rule classifier's
keyword confidence no longer skips the call, and a failed call writes no
verdict (the fragment keeps its previous classification, ``complete`` is
false). A job with no model to run — a keyless job on a managed vault
included, which until now silently ran ``rules`` and reported success —
fails with ``failure_code: "inference_unavailable"`` (0.41); the escalate-only
privacy-tier pass still runs first. ``creek.classify``'s MCP result loses
``skipped_high_confidence``, and its ``llm_call_failed`` is no longer a
subset of ``classified``. ``0.41`` stays served.

0.41.0 (#2152): a pipeline pass that no inference route can run says so. The
closed ``JobFailureCode`` on ``GET /v1/jobs/{job_id}`` (and on the ``jobs``
rows of ``GET /v1/pipeline/status``) gains ``inference_unavailable``: the
embedding model cannot load and no pool is live, or an ``llm`` classification
has no reachable provider. ``ErrorCode`` gains the same spelling, a third
``503`` with ``retry_after_operator_action``, served by the synchronous
``POST /v1/links`` stages for the same condition. Both are matched by exact
equality on the tools' fixed reasons, never on vendor text, and carry no model
name, cache path or loader error. The code is final for the vault until its
operator adds a model or a pool: do not resubmit. A caller declaring an
earlier minor is served what it always was, byte for byte: ``failure_code:
null`` on the job, ``503 unavailable`` on the link route. No route, request
or success body moves; ``0.40`` stays served.

0.40.0 (#2182): ``POST /v1/classifications`` can be scoped to the caller's own
journal entries. ``ClassificationRequest`` gains the optional
``journal_external_ids`` (1 to 100 ids a ``PUT /v1/journal-entries`` could have
been made under). They resolve only inside the caller's own journal namespace
(the unscoped pre-0.16 location too when one consumer is configured), through
the journal ledger, and the pass visits only those fragments: nothing else
under ``01-Fragments`` is listed or parsed. An id that resolves to nothing is
skipped silently and the response stays counts only, so the scope is not an
enumeration primitive. A scoped pass appends no ``classified`` /
``praxis_scanned`` stage-log line, and an ``llm`` one persists its resolved
scope on the durable job. A caller declaring an earlier minor that sends the
field is refused ``invalid_request``. No route, response model, status or
error code moves; ``0.39`` stays served.

0.39.0: every essay writing path reports its end-state voice rating, the one
0.38 gave ``creek.revoice``. ``creek.draft``, ``creek.author`` and
``creek.mission`` ``ok`` responses gain ``voice_rating`` (``in_voice``,
``voice_distance``, ``voice_distance_upper``, ``diverging``,
``signature_gaps``; ``null`` when the vault has no usable fingerprint), as do
the ``creek.jobs.read`` results of a detached draft or author run, and a
saved draft or mission carries it in its frontmatter. Off-voice is reported
and logged to ``00-Creek-Meta/voice-ratings.jsonl``, never refused. An
owner-voiced letter is rated into that ledger too, with no wire change.
``creek.draft`` now runs the voice-fidelity guard over MCP as ``creek draft``
does: it was never handed the owner's fingerprint, so ``voice_guard_status``
read ``skipped:disabled`` whatever the vault configured; it now reflects the
vault (``skipped:no_fingerprint`` without one) and an off-voice draft gets the
guard's one bounded rewrite. No ``/v1`` route, wire model or capability
moves; ``0.38`` stays served.

0.38.0: ``creek.revoice`` is judged on its end state, not on how many words
changed. Each rewrite is rated against the vault's voice fingerprint
(``voice_distance`` against ``ai_style.voice_distance_upper``) and checked for
fidelity (headings, citations). An off-voice rewrite gets the one bounded
retry, then the better-rated attempt is **returned**, never refused:
``voice_check.voice_applied`` is the rating's ``in_voice`` and the new
``voice_check.voice_rating`` carries ``in_voice``, ``voice_distance``,
``voice_distance_upper``, ``diverging`` and ``signature_gaps`` (closed
feature keys only). Both are ``null`` when the vault has no usable
fingerprint. ``voice_check`` loses ``rewritten_ratio``,
``copied_sentence_ratio``, ``opening_similarity``, ``unchanged_sections``,
``style_distance_source`` and ``style_distance_output``. The refusal reason
``insufficient_transformation`` is retired; ``no_owner_voice`` and
``fidelity_violation`` remain. Every rating is appended to the vault's
content-free ``00-Creek-Meta/voice-ratings.jsonl`` for monitoring. No
``/v1`` route, wire model or capability moves; ``0.37`` stays served.

0.37.0 (#2147): ``GET /v1/pipeline/status`` counts the caller's whole corpus
per stage. ``PipelineStatusResponse`` gains ``totals``: ``documents`` (every
upload document of the caller, one per ``external_id``, every tier) and
``stages``, one ``{stage, covered, partial, failed}`` row per
``PipelineStage`` in pipeline order, zero rows included. The three counts are
disjoint and follow the outcome the document's own ``stages`` row carries —
both come from one function, so they cannot disagree — and what is left of
``documents`` is what the stage has not run over. Totals ignore ``limit`` and
the tier ceiling (a count names nothing; no filename, id or path is added)
and are read from the upload receipts and the stage log alone, so the
``documents`` list stays clamped to 200 and no fragment is opened for a
document that is only counted. The field is sent to a caller declaring
``0.37``; one declaring ``0.34`` to ``0.36`` gets the body its minor
published, byte for byte, and the totals are not computed for it. New wire
models ``PipelineTotals`` and ``PipelineStageTotal``. No route, status or
error code moves; ``0.36`` stays served.

0.36.0 (#2127): reflections and letters name the threads, eddies and praxis
the entry actually touches. ``ReflectionResponse`` gains the optional
``related_threads`` (at most 2 ``{id, title, status}``, status
``active``/``dormant``/``resolved`` from the page's ``02-Threads/``
subfolder) beside the 0.9 fields, and ``creek.reflect`` results gain the same
key. ``LetterResponse`` gains ``related_praxis``, ``related_eddies`` and
``related_threads``, selected for the letter's source entry by the
reflection's own seed gate (its nearest corpus fragments) and admitted by
:mod:`creek_mcp.compiled_pages`: a page is named only when a seed fragment is
one of its sources, every source is within the caller's ceiling and its
membership is complete. Every key is omitted when nothing qualifies — never
padded, never present-and-empty — and for a caller declaring ``0.35`` or
earlier. No page body crosses the wire and the letter prompt is unchanged.
New wire models ``RelatedThread`` and enum ``ThreadLifecycle``. No route,
status or error code moves; ``0.35`` stays served.

0.35.0 (#2126): letters and reflections write in the owner's own voice when
the vault holds it, and say so. ``POST /v1/letters/{external_id}`` and
``POST /v1/reflections`` build their style from the Writing Desk voice stack:
owner-authored, source-free style skills (voice-core and the
``conversational`` register), the owner's register samples admitted at the
declared ceiling (as a numeric profile, never their words), and the persisted
voice fingerprint when the ceiling admits ``personal``. Never canonical
signatures, borrowed ``11-Other-Authors`` material, or earlier AI letters and
reflections. ``LetterResponse`` and ``ReflectionResponse`` gain the optional
``voice`` (``owner`` | ``higher_self``), served from 0.35 and omitted below;
``creek.reflect`` results gain the same key. A ``/v1`` caller declaring an
earlier minor cannot read ``voice``, so its prompt keeps the generic Higher
Self voice, byte for byte. A vault-written letter records
its voice in its Voice Draft, so an ``unchanged`` repeat reports it. ``creek
fill`` now builds the voice fingerprint. No route, status or error code moves;
``0.34`` stays served.

0.34.0 (#2124): ``GET /v1/pipeline/status`` joins the ``pipeline`` capability
and is served only to a caller declaring 0.34 or later (``RouteSpec.since_minor``;
an earlier minor is refused ``incompatible_version``). It returns every
scaffolded ontology folder with its note count, ``last_written_at`` and its
writer — or, for a folder no stage fills, ``writer: null`` with a closed
``writer_reason`` — the caller's most recent uploads (``limit``, default 50,
clamped to 200) with the stages each has been through (``ingested``,
``classified``, ``praxis_scanned``, ``linked:<method>``, each ``ok`` /
``partial`` / ``failed``), and the caller's recent durable pipeline jobs. Stage
rows come from two new append-only records: upload receipts beside the ingest
ledger, and a stage log the classify and link tools append. Counts are every
tier; a document with any fragment above the caller's ceiling is withheld and
counted in ``documents_withheld``. No body or title crosses. The read is
side-effect-free. No other route, body, status, error code or MCP tool shape
moves; ``0.33``, ``0.32`` and ``0.31`` stay served.

0.33.0 (#2123): a Substack export uploaded as loose files is identified file
by file. ``creek.upload`` of a ``posts.csv`` whose header carries Substack's
``post_id``, ``post_date`` and ``is_published`` returns the new
``status: "manifest"`` (``source_type: "substack"``, ``manifest_posts``) and
writes no fragment; its rows date and title posts uploaded afterwards, joined
only into a post at the manifest's tier or above. A ``<post_id>.<slug>.html``
upload carrying Substack's markup, or listed in such a manifest, routes to
the Substack ingestor (``source_type: "substack"``) instead of ``document``.
``POST /v1/uploads`` answers the manifest ``202``
``UploadManifestResponse`` to a caller declaring 0.33; a ``0.32`` caller is
served ``415 unsupported_source``. ``0.32`` stays served.

0.32.0 (#2122): classification materialises ``04-Praxis/``. ``creek.classify``
and ``POST /v1/classifications`` (and ``creek process``) now end with a
post-pass, inside the same content-mutation lock, that writes one
``status: proposed`` praxis page per ``praxis_potential: explicit`` fragment
lacking one, ``derived_from`` that fragment and stamped with its tier. Before
it, ``related_praxis`` on ``/v1/reflections`` could never be non-empty.
``creek.purge.*`` results gain the integer ``praxis_pages_removed``: a page
whose only source is the purged fragment copies its first sentence, so it is
deleted rather than id-scrubbed. No ``/v1`` route, wire model or capability
moves; ``0.31`` stays served.

0.31.0 (#2121): every ``503 temporarily_unavailable`` served to a caller
declaring 0.31 or later carries an advisory ``Retry-After: 30``, whichever
layer refused it. The case that earned it is an upload, journal write or
pipeline request meeting the vault content-mutation lock while a classify or
link pass holds it for its whole run: the refusal said only "transient", so a
bulk seeder guessed, gave up, and most of a folder never landed. The value is
the constant :data:`~creek_mcp.httpapi.errors.TRANSIENT_RETRY_AFTER_SECONDS`,
not a figure derived from the running pass, and like ``429``'s it is a hint
outside ``retry-policy.json``. A caller declaring 0.30 or earlier is served
the response its minor published, byte-identical, with no header. No route,
body, status, error code or MCP tool shape moves; ``0.30`` stays served.

0.30.0: ``creek.revoice`` judges whether it applied the owner's voice. It is
grounded in owner-authored style skills or the owner's register samples,
re-screened (self-authored, ``voice_weight > 0``) and admitted at the declared
ceiling. A deterministic gate checks fidelity (headings, citations),
per-section transformation, the opening, and style shift toward the owner's
measured profile; one bounded retry adds owner excerpts. A failing rewrite
returns ``status: "refused"`` with ``reason`` ``no_owner_voice``,
``insufficient_transformation`` or ``fidelity_violation`` and a content-free
``voice_check``, never the rejected text. ``ok`` responses gain
``voice_check``. A detached voice refusal ends ``succeeded`` with that closed
reason. No ``/v1`` route, wire model or capability moves; ``0.29`` stays served.

0.29.0 (#2075, follow-up to #2066): ``GET /v1/jobs/{job_id}``'s closed
``failure_code`` vocabulary gains ``busy``. A durable ``llm`` classification
or ``embeddings`` link job whose pass timed out on the vault content-mutation
lock used to end ``failed`` with ``failure_code: null`` — indistinguishable
from an operator fault — although the synchronous routes answer the same
condition ``503 temporarily_unavailable`` since #2066. It now ends ``failed``
with ``busy``: transient, resubmit the same request. The code is matched by
exact equality on the tools' fixed busy reason, and the job's private
``failure_reason`` is unchanged. A caller declaring 0.26 through 0.28 vendored
a closed vocabulary without ``busy`` and is served the ``null`` it always
received; below 0.26 the key stays absent; ``request_key_rejected`` is served
from 0.26 on as before. Every published code carries its own since-minor in
:data:`~creek_mcp.api.models.JOB_FAILURE_CODE_SINCE_MINOR_BY_CODE`. No MCP
tool's shape moves. ``0.28`` stays served.

0.28.0 (ADR-0015): a writer's request-scoped key refused by its vendor
(``401``/``403``) on ``POST /v1/reflections`` or
``POST /v1/letters/{external_id}`` is served as the new closed code
``request_key_rejected``, ``424 Failed Dependency``, retry disposition
``terminal``. Both routes used to catch the typed
``RequestKeyRejectedError`` 0.26 introduced as a plain ``RuntimeError`` and
serve ``503 temporarily_unavailable``, so the consumer told the writer to wait
and try again — which can never clear a rejected key. The message is one
constant about the key and nothing else, and the vendor was dialled once.
``424`` because the OpenAPI document carries one response object per status
and every other plausible one is taken; the request failed because the request
it depended on, the vendor call, did. A caller declaring a minor below
:data:`~creek_mcp.api.models.REQUEST_KEY_REJECTED_SINCE_MINOR` is served the
``503 temporarily_unavailable`` it has always received, byte-identical but for
the correlation id, through the one
:func:`creek_mcp.httpapi.generation.served_error_code`. The operator's own key
refused by its vendor is unchanged: only the writer's key is the writer's to
replace. No MCP tool's shape moves, because no MCP call carries a request key.
``0.27`` stays served.

0.27.0 (#2033, adepthood#3579): ``/v1`` publishes a thirteenth capability,
``export``, served by ``GET /v1/export?cursor=&limit=``: the owner's own
vault-held content — every staged upload and attachment as its original bytes,
and every fragment file verbatim with its tier, primary frequency, phase,
source platform and originating document. It is the one ``/v1`` read that is
not ceiling-governed, so ``intimate`` content crosses, and for that reason it
is served only to the vault's **sole** configured consumer (a managed vault
mounts exactly one); any other configuration is ``403 privacy_refused``. Pages
are bounded by count (default 50, clamped to 200) and by 10 MiB of raw
content; the opaque cursor encodes an on-disk key, so it survives a restart.
Five wire models (``ExportQuery``, ``ExportDocument``, ``ExportFragment``,
``ExportResponse``, ``ExportTier``) widen the contract, and ``TierModel``'s
``intimate_never_egresses`` description now states its scope and this one
exception. ``0.26`` remains served without seeing or reaching the route.

0.26.0 (#1877, ADR-0015): a writer's request-scoped key refused by its vendor
(``401``/``403``) is fatal for an ``llm`` classification pass. The pass stops
at the first refusal without retrying, ``creek.classify`` returns a refusal
rather than a completed pass, and the ``/v1`` job ends ``failed``.
``GET /v1/jobs/{job_id}`` gains ``failure_code``, a closed vocabulary whose one
value, ``request_key_rejected``, tells the consumer to ask the writer for a new
key; every other outcome reports ``null``. The field is omitted for callers
declaring a minor below 0.26, whose failed body is unchanged, and ``0.25``
stays served.

0.25.0: ``reading-recommendations`` adds a bounded, evidence-backed selection
of one caller-supplied available chapter through the configured generation
router. IDs and quotations are independently validated. Results are cached
only in bounded, vault-scoped process memory and invalidated on journal
mutations. The operation never accepts a writer's request-scoped provider key.
Every earlier minor remains served without seeing or reaching this operation.

0.24.0 (adepthood#3545): authenticated ``GET /v1/capabilities`` gains optional
``agent_mcp`` discovery metadata. Its resource and authorization-server issuer
come from this allocation's mounted OAuth MCP configuration, and it is null
when MCP, OAuth or public routing is unavailable. Managed private TLS remains
unavailable because its outer router proxies only ``/v1``; Fly replay can
advertise its real public resource. A shared edge's unauthenticated RFC 9728
metadata is never used as allocation readiness evidence. The field is omitted
for callers declaring a minor below 0.24, while unversioned discovery publishes
the current shape. Every earlier content minor, including 0.22, stays served.

0.23.0 (#1981): MCP adds ``creek.revoice``, a DESK-granted transformation
of caller-supplied text through the owner's voice skills. Detached output is
available through ``creek.jobs.read`` only in bounded process memory, to its
initiating agent at an adequate ceiling; no body is saved to drafts or durable
job records. No ``/v1`` route or payload shape changes. Handshake metadata
advertises the new version; ``0.22`` and earlier supported minors remain served.

0.22.0 (#1968): ``/v1`` publishes an eleventh capability, ``agent-activity``,
served by ``GET /v1/agent-activity?limit=&since=``: a content-free projection
of the MCP audit chain, so a person can see what each connected agent asked
their vault for and when. Each row is ``{consumer, tool, at, outcome}`` with
``outcome`` closed at ``admitted | refused``; no argument summary, fragment id,
path, hash or prose crosses. ``limit`` defaults to 50 and is clamped to 200;
malformed log lines are counted in ``skipped`` rather than failing the route.
The chain is read, never rewritten, and not re-verified per request. Three
wire models (``AgentActivityQuery``, ``AgentActivityRow``,
``AgentActivityResponse``) and the first published query parameters widen the
HTTP contract. Alongside it the MCP adapter audits a remote call refused for a
ceiling above ``personal`` as ``"outcome": "refused"`` under the tool name
only, so such an attempt shows on the card; no tool's return shape moves.
``0.21`` remains served without seeing or reaching the route.

0.21.0 (#1903 step 6, ADR-0016): **one cap, one surface.**
``rate_limited`` is served on ``POST /v1/letters/{external_id}`` as well as on
``POST /v1/reflections``, so a caller refused admission for a model call is
told the same thing by both model-backed routes it can meet that refusal on —
the same
``429``, the same closed code, the same envelope and the same advisory
``Retry-After``, through the one
:func:`creek_mcp.httpapi.generation.served_error_code`.

The cap itself does not move and never was per route: both routes resolve the
one ``generation`` stage through ``_bounded_generation_factory``, so the refusal
is the shared pool's admission decision or the ``429`` of whichever vendor the
call reached, and a single budget was already answering both. This server mints
no cap of its own — it keeps no counter — and the pool request shape carries no
route, so a per-route budget could not exist even in principle; whether the
pool's budget is per vault or per account is not visible from here.

What 0.19 left split was the
*reporting* — a cap arriving mid-letter was collapsed into the
``temporarily_unavailable`` that every other provider failure earns, because
``ProviderRateLimitError`` subclasses ``RuntimeError`` and the letter tool
caught the base class. A caller rate limited on one route and silently told an
outage story on the other is being told two things about one limit.

No model, field, status or route is added; ``429`` was already in the published
set. The one thing that moves is which route documents and reaches the code, so
it is withheld from callers below
:data:`~creek_mcp.api.models.LETTER_RATE_LIMITED_SINCE_MINOR` and every ``0.20``
letter response stays exactly as ``0.20`` published it. ``0.20`` therefore stays
in the window.

**It is 0.21 and not 0.20 for the reason this record exists.** 0.20 was already
published by #1938 for ``keyless_inference``, so 0.20 is a minor that already
describes this path; a consumer that negotiated it for that field never agreed
to a ``429`` on a letter. Serving one to it would be the move this contract's
whole version window forbids, and would be the ``incompatible_version`` class of
failure rather than a cosmetic one.

0.20.0 (#1938): ``GET /v1/capabilities`` gains ``keyless_inference``. It is
``false`` when this vault is certain that a model call carrying no writer key
will be refused before any model is dialled. Today that means a managed vault
with no shared pool pinned: it ships no inference runtime and refuses its
operator's cloud key. ``inference_pool: false`` could not say this, because a
self-connected vault running its own model reports the same. Without the field
a consumer could only learn it by charging a writer, dialling, and refunding a
``temporarily_unavailable`` that retrying never clears. ``true`` means a
keyless call may be attempted, which is all a self-connected vault has ever
promised. The field is withheld from callers below 0.20, so every response a
``0.19`` consumer can reach is byte-identical, and ``0.19`` stays in the window.

0.19.0 (#1894, ADR-0016): **provenance, and the admission refusal the shared
inference pool needs.** Three additions, all gated on this minor.

``inference_source`` is published on :class:`creek_mcp.api.models.ReflectionResponse`,
:class:`~creek_mcp.api.models.LetterResponse` and
:class:`~creek_mcp.api.models.ClassificationResponse` (which a consumer reads
inside ``JobStatusResponse.result``): the route that answered, one of
``pool:creek``, ``pool:attested:<vendor>``, ``request_key:<vendor>`` or
``local``. It is ADR-0016 Decision 1 item 11's "every answer names its route",
and it is what lets adepthood treat an answer whose route differs from the one
it disclosed as its existing ``409`` stale-route refusal. The field is
**absent** rather than guessed on an answer this vocabulary does not label —
neither an operator's own cloud key on a self-hosted vault nor an attested
enclave is the pool, the writer's key or local, the enclave because it is
unreadable without being on-device — and absent on a pass that called no model
at all, such as ``method=rules`` classification. A label the server cannot
stand behind would be worse than no label, because the consumer's whole use for
the field is to detect a route it did not expect.

``GET /v1/capabilities`` gains ``inference_pool``: whether this vault answers
model calls from the shared pool, so a consumer can detect the route before
dialling rather than inferring it from the first answer.

``rate_limited`` joins the closed error vocabulary — HTTP **429**, disposition
``retry_with_backoff`` in the published ``retry-policy.json``, with an advisory
``Retry-After`` header that is deliberately outside that table. It is the pool's
admission refusal (Decision 1 items 4 and 8): a per-vault cap, not an outage,
and a writer should be shown a wait. It is served **only** to callers declaring
0.19 or later; an older minor keeps receiving ``temporarily_unavailable``, which
is what it has always received for a shed request and what its vendored closed
vocabulary can name. ``429`` joins the published status set.

``0.18`` stays in the window: every response a ``0.18`` consumer can reach is
byte-identical, because all three additions are withheld from it.

0.18.0 (#1873, ADR-0015): a writer's request-scoped provider key.
``POST /v1/reflections``, ``POST /v1/letters/{external_id}`` and
``POST /v1/classifications`` publish two optional headers,
``X-Creek-Provider`` (``anthropic`` | ``openai``) and
``X-Creek-Provider-Key``. On a managed vault the key powers that request's
OPEN and PERSONAL model calls through the vault's own grounding and voice
pipeline, and is never stored, logged or echoed; INTIMATE is still forced
local or refused by the one router chokepoint, and the operator's own cloud
key stays refused. A malformed pair is ``invalid_request``. ``GET
/v1/capabilities`` gains ``request_key_providers``, the providers this vault
will spend a writer's key on (empty on a self-connected vault), served only to
callers declaring 0.18 or later so a ``0.17`` consumer validating closed sees
its vendored shape. ``0.17`` remains served.

0.17.0 (#1862): ``/v1`` publishes ``letters`` and
``POST /v1/letters/{external_id}``: the vault itself expands one margin note
into its Voice Draft letter, so a vault-bound writer's letter never leaves the
vault for an app-side provider. Generation routes through the same tier-keyed
``generation`` chokepoint reflection uses, so an above-ceiling request is
refused before any model and an intimate-routed one is forced local or
refused. The letter is stored as the AI-attributed Voice Draft at the same
caller-owned id, retractable by the existing ``DELETE
/v1/voice-drafts/{external_id}``, and a repeat returns the first letter
unchanged without a second model call. The new route and two closed models
widen the HTTP contract; ``0.16`` remains served without seeing or reaching
them.

0.16.0 (#1799): ``/v1`` publishes ``journal-withdraw`` and
``DELETE /v1/journal-entries/{external_id}``, the consumer-scoped,
idempotent destructive inverse of journal upsert. A complete response means
the staged source, fragment, ingest-ledger membership, references, and
retrieval-facing derived state were removed and persistent index/provenance
membership was removed or tombstoned; partial cleanup is retryable and never
reported as success. The new route and closed response model widen the HTTP
contract; ``0.15`` remains served without seeing or reaching them.

0.15.0 (#1727): ``/v1`` publishes an eighth capability,
``voice-drafts``, over one caller-owned ``external_id`` resource. ``PUT``
creates or atomically updates the AI-authored draft, ``GET`` recalls the same
persisted document, and ``DELETE`` retracts it after a source entry becomes
intimate. The write/read models carry fixed AI attribution — ``author=ai``,
``author_slug=ai-as-user`` and ``voice_weight=0`` — and the on-disk fragment
uses the same metadata under ``11-Other-Authors/ai-as-user/``, so mirrored
model prose is readable as evidence but can never enter the owner's voice
corpus. The route set and five wire schemas widen the HTTP contract; ``0.14``
remains served and is neither told about nor allowed to reach the capability.

0.14.0 (#1605): ``POST /v1/classifications`` now admits ``method=llm`` and
``POST /v1/links`` admits ``method=embeddings`` as durable asynchronous jobs.
Both return ``202`` with an opaque job id; ``GET /v1/jobs/{job_id}`` reports a
closed queued/running/succeeded/failed lifecycle and, on success, the same
counts-only model the synchronous route returns. Existing short methods keep
their byte-identical ``200`` responses. Records are atomically persisted
inside the vault, bound to the authenticated consumer, and an active record
owned by a prior server instance becomes ``failed`` after restart instead of
remaining plausibly live forever. No fragment id, path, title, prose, or tool
error enters either job response. LLM execution still goes through
``classify_tool`` and ``ModelRouter._enforce_local_for_intimate``, preserving
the intimate-never-cloud chokepoint. The route, request enums, two wire models,
and ``202`` response widen the HTTP contract, so the minor moves and ``0.13``
is retained in the compatibility window.

0.13.0 (#874): one new **read-only** MCP tool, ``creek.classify.entry``. It
takes an ``entry_ref`` and a ``privacy_tier_ceiling`` and reports the
classification that fragment **already carries on disk** — ``frequency``,
``phase``, ``privacy_tier`` and ``classification_method``. It computes
nothing: no rule classifier on demand, no LLM, no persisted verdict. The tool
surface widened, so the minor moves; it cannot be a patch, because a consumer
negotiating capabilities meets a tool name it never agreed to. **No ``/v1``
route, capability, wire model, error code, status or schema moves**, so this
is a pure MCP-surface bump of the 0.3/0.4/0.6/0.7 kind and
:data:`creek_mcp.api.models.SUPPORTED_CONTRACT_MINORS` widens to keep ``0.12``
served.

**What it closes.** A consumer could write a journal entry and could not ask
what the ontology made of it. ``creek.journal`` already returns ``fragment_id``
as a required field on both transports, so ``journal → fragment_id →
creek.classify.entry`` is a complete round trip with **zero change to the
journal surface** — which is why the capability landed here rather than as an
inline field on ``creek.journal``. Inline would have been a constant in
disguise: ``run_ingest`` never runs the frequency/phase classifier, so the
answer would have been ``unclassified`` on every call forever.

That fact is now published rather than merely true. A freshly written entry
reads ``frequency="unclassified"``, ``phase="unclassified"``,
``classification_method="none"`` until a pass runs, and the tool's fourth field
is what makes that legible: the provenance stamp is written unconditionally by
any classify write, so ``method="rules"`` with ``frequency="unclassified"``
means *a pass ran and could not classify this*, while ``method="none"`` means
*no pass has run*. The remedy for the latter is the route that shipped at
``0.10.0`` — run ``creek.classify`` or ``POST /v1/classifications``, then read.

Nothing is newly disclosed. The four published values are bounded enum-valued
strings, already served at strictly broader granularity by
``creek.state.render``, ``creek.wheel`` and the compiled layer, and strictly
less than ``creek.reflect`` — which returns model-generated prose grounded in
the fragment *body* — already publishes over the same id namespace. The tool
is ``GATED`` on the shared ``refuse_above_ceiling`` primitive against the
fragment's current **persisted** tier, never a caller-declared one, failing
closed to ``intimate`` for an id that resolves to nothing (a fragment with no
``privacy_tier`` key did so too until ADR-0021, and reads as ``personal``
since). ``classification_method`` is **clamped** to the three
published methods rather than echoed, because raw frontmatter is arbitrary
user-controlled bytes.

0.12.0 (#1292): ``creek.redact.scan``'s ``statistics`` object gains a fifth
typed key, ``files_skipped_symlink`` — the count of symlinked children the
scan declined unopened because their target resolves outside the scanned
root. The counter has existed on ``ScanSummary`` since #1087 and has been
rendered into ``report_markdown`` ever since; it simply never reached the
wire, so a consumer was told how many files were skipped as binary and by
extension and never how many were declined for pointing out of the subtree.
A tool's return shape moved, so the minor moves: it cannot be a patch,
because a client validating the payload closed meets a key it never
negotiated. **No ``/v1`` route, capability, wire model, error code or status
moves**, so this is a pure MCP-surface bump of the 0.3/0.4/0.6/0.7 kind and
:data:`creek_mcp.api.models.SUPPORTED_CONTRACT_MINORS` widens to keep
``0.11`` served. The key is **unconditional** on the wire — it renders at
zero — while the markdown row stays conditional on being non-zero, which is
deliberate: a report line that fires on every scan is noise, while a typed
field whose presence varies is a second contract. Nothing new is disclosed:
the counter is a bare integer carrying no path, filename, target name or PII
type; the identical count already reached the identical audience through
``report_markdown``; and a refusal still carries the canonical four keys
with no ``statistics`` block at all, so it cannot become a skip-count oracle
over a subtree the caller was refused.

0.11.0 (#1568): two more routes under the **existing** ``drive-connector``
capability — ``POST /v1/connectors/drive/authorizations`` and ``POST
/v1/connectors/drive/authorizations/{state}``. The minor moves because the
route set widened; the capability list does not, because a consumer cannot
usefully negotiate "may I sync" apart from "may I connect", and a server
advertising sync-without-connect would be advertising half a connector.

**What it closes.** The last unmet clause of the seeding epic (#1523).
``/v1`` could sync Drive and disconnect it and could not *connect* it: the
first authorisation was ``creek gdrive --download`` on the host, whose
``InstalledAppFlow.run_local_server(port=0)`` opens a browser on the server.
With these two routes a user connects Drive over the network, with no CLI and
no shell access on the vault host.

**How, and why it is shaped that way.** ADR-0012 option C: Creek holds the
Google **web** client secret and mints the authorization URL; the *caller* owns
the redirect URI and the browser leg; the authorization code comes back over
the caller's existing bearer. The alternative — a callback endpoint on this
server — would need the first anonymous path
:class:`creek_mcp.httpapi.auth.BearerAuthMiddleware` has ever had, because a
Google redirect is a browser navigation carrying no ``Authorization`` header.
Option C needs no such exemption, no public hostname and no TLS this server
controls.

**Three wire models ride along** (``DriveAuthorizationRequest``,
``DriveAuthorizationResponse``, ``DriveAuthorizationExchangeRequest``) and **no
new error code**: an unknown, expired, consumed or Google-refused
authorization is the published ``unavailable``, all four identical, because
telling them apart would describe which authorizations this server has
outstanding.

0.10.0 (#1570): a seventh capability, ``pipeline``, served by two routes —
``POST /v1/classifications`` and ``POST /v1/links``. Additive in exactly the
0.8.0 / 0.9.0 shape: ``SUPPORTED_CONTRACT_MINORS`` widens to keep ``0.9`` and
everything below it served, and a client pinned under 0.10 is neither told the
capability exists nor served it, because both halves read
:data:`creek_mcp.api.models.CAPABILITY_SINCE_MINOR`. No existing response
shape, field, status or error code moves.

**What it closes.** Until now ``/v1`` could ingest and nothing else:
``creek.classify`` and ``creek.link`` existed only as MCP tools, so a vault
seeded entirely over the network held fragments with no APTITUDE frequency, no
Archetypal Wavelength phase and no resonances — inert, with nothing erroring.
The seeding epic's Definition of Done promises fragments land
*"correctly-typed, correctly-tiered — over the network, with no CLI and no
shell access"*, and typing and tiering are what these two passes produce.

**What it deliberately does not add.** ``classify --method llm`` and ``link
--method embeddings`` are absent from the wire enums, so they are unreachable
in the *type* rather than refused at runtime. Both are minutes-to-hours of work, and
these are **write** routes, which since #1109 deliberately run to completion
rather than being shed at the thirty-second deadline — abandoning a vault
mutation to meet a deadline would report a failure for work that landed. So the
caller would simply wait minutes to hours with no refusal to act on. Reaching
them over the network needs an asynchronous job surface this contract does not
have; until then they remain an operator step on the host. That is **not** a
promise that the served members all finish inside the deadline either:
``eddies`` and ``threads`` cluster over embeddings and so fill the parquet
cache with a *local* model pass on a cold vault, which a first call can far
outrun. They ship anyway because the pass is idempotent and the cache keeps
what it computed, so a client that hangs up and retries converges (#1605).

**This is the first double-digit minor.**
:func:`creek_mcp.api.models.minor_at_least` compares componentwise as integers
precisely for this day: read as text, ``"0.10"`` sorts *below* ``"0.8"``.

0.9.0 (#1527 / #873): two additive changes ship at this minor. Both widen
``SUPPORTED_CONTRACT_MINORS`` rather than shift it, and neither takes anything
away from a client pinned below 0.9.

**#1527 — a sixth capability.** ``/v1`` publishes ``drive-connector``,
served by three routes on the existing read-only Google Drive OAuth connector:
``GET /v1/connectors/drive`` (connection state), ``POST
/v1/connectors/drive/syncs`` (one incremental sync) and ``DELETE
/v1/connectors/drive`` (revoke and erase the cached token). Shaped exactly like
0.8.0 and additive for the same reason: a client below 0.9 is neither told the
capability exists nor served it, because both halves read
:data:`creek_mcp.api.models.CAPABILITY_SINCE_MINOR`. Three wire models ride
along (``DriveConnectorStatusResponse``, ``DriveSyncResponse``,
``DriveDisconnectResponse``) and **no new error code** — the connector's
refusals are the published ``unavailable`` and ``temporarily_unavailable``,
which is deliberate: a code minted for "Drive is not connected" would be a
Drive-specific fact on a shared error table.

**What this bump does not add is the authorisation step.** Granting Drive
access still happens locally, through ``creek gdrive --download``: the cached
credential is an installed-app loopback flow, which needs a browser on the
machine holding the client secret, and no ``/v1`` route begins, completes or
carries one. The token stays server-side and never crosses the wire in either
direction.

**#873 — two optional reflection fields.** ``creek.reflect`` and ``POST
/v1/reflections`` may now carry two **optional** fields — ``related_praxis``
and ``related_eddies`` — naming the
compiled-layer structures the reflected entry belongs to. Shape-wise this is a
0.5.0-shaped bump: two optional response fields on one published ``/v1``
response, plus two new wire models (``RelatedPraxis`` / ``RelatedEddy``) and the
schemas for them. No route, no capability, no error code, and no *required*
field moves, so ``SUPPORTED_CONTRACT_MINORS`` widens rather than shifts and a
``0.8`` client keeps being served.

Be precise about what it costs that client, because "nothing" is not the honest
answer: the route drops both keys when nothing qualified, so the common case is
byte-identical — but a reflection that *does* find an admitted eddy or praxis
carries two extra keys regardless of the minor the caller negotiated, and a
``0.8`` consumer validating closed sees them in exactly that case. Retained on
the 0.5.0 reasoning: refusing every ``0.8`` request outright is strictly worse
than serving one that occasionally carries a field the client can ignore, and
the window is published on ``GET /v1/capabilities`` for a client that wants to
move.

The bump is what makes the addition *detectable* rather than silent, and that
matters more here than for ``warnings`` at 0.5.0, because these fields are
compiled artifacts: a consumer needs to know the field exists in order to know
that its absence means "nothing qualified or nothing was admitted" rather than
"this server is too old to answer". Admission itself is unchanged — a compiled
page reaches the wire only when every fragment it was compiled from is within
the caller's ceiling, and the remote cap still stops any network consumer
declaring more than ``personal``.

0.8.0 (#1524): ``/v1`` publishes a **fifth capability**, ``upload``, served by
``POST /v1/uploads``. This is the first bump since 0.2.0 that adds a route
rather than only moving the MCP tool surface, and it is the reason the previous
four bumps all had to widen ``SUPPORTED_CONTRACT_MINORS`` rather than shift it:
a client pinned to an older minor is answered by a ``GET /v1/capabilities`` that
does **not** list ``upload``, and ``POST /v1/uploads`` refuses it with
``incompatible_version``, because a capability a client's vendored contract does
not describe is one it must not be silently handed. Both halves read the same
:data:`creek_mcp.api.models.CAPABILITY_SINCE_MINOR` table. Three further
additions ride along, all of them additive: two wire models
(``UploadRequest`` / ``UploadResponse``), one error code
(:attr:`~creek_mcp.api.models.ErrorCode.UNSUPPORTED_SOURCE`) and — with it —
``415`` joining the published status set, which is the one part of this bump an
older client can meet on a route it already calls only if it starts calling a
route it was never told about. ``creek.upload`` itself is unchanged: the route
delegates to :func:`creek_mcp.tools.upload.upload_tool` and reimplements nothing.

0.7.0 (#1494): ``creek.journal`` and ``creek.upload`` now **require** an
explicit ``tier``. Both used to default it to ``open``, so a client that
omitted the field had its content filed in the clear; both now return
``{"status": "refused", ...}`` naming the missing ``tier``. An input becoming
mandatory is a strictly larger break than the optional *response* field that
carried 0.5.0 for these same two tools, so it cannot carry less than a minor.
This row also covers ``creek.save``, which took the identical break for issue
#1434 — shipped as PR #1495, one commit before this one — without a bump. Both
numbers are given because the rest of the tree cites the issue while the
missing bump is a property of the PR: a miss, not a precedent, and cheaper to
absorb into this row than to leave the published version silent about a
mandatory input on a third write verb. **No ``/v1`` wire shape moves**:
``JournalUpsertRequest.tier`` never had a default, and ``creek.upload`` has no
``/v1`` route at all, so this is a 0.3.0/0.4.0-shaped bump and
``SUPPORTED_CONTRACT_MINORS`` is widened rather than shifted.

0.6.0 (#1453): ``creek.purge.*`` results carry two new erasure counters,
``ledger_rows_removed`` (ingest-ledger rows erased by a scoped purge) and
``meta_artifacts_removed`` (files destroyed by the deny-by-default sweep of
``00-Creek-Meta/`` during a whole-vault purge). ``_result_payload`` forwards
every field of the result model, so both reach the wire without any payload
code change — which is exactly why the minor has to move: a client validating
the payload closed would otherwise meet two keys it never negotiated. Both are
plain integers and neither can carry vault content.

0.5.0 (#1372): ``creek.journal`` and ``creek.upload`` now return the
content-free ``warnings`` their ingest run produced, and ``creek.link``
returns the three cluster-health counts the CLI console renders. Bumping a
minor for three tools gaining response fields follows the precedent set by
0.3.0 (one new tool) and 0.4.0 (one new status value).

**Bumping this string is not sufficient on its own.**
:data:`creek_mcp.api.models.SUPPORTED_CONTRACT_MINORS` derives its head entry
from here, so the outgoing minor has to be added to that tuple by hand in the
same change or every client still sending it is refused.
"""

ONTOLOGY_VERSION: Final[str] = "aptitude-wavelength/2026-05-23"
"""Pinned version of the shared APTITUDE-frequency and Archetypal-Wavelength
vocabularies — the same two axes the module docstring names, versioned
together, which is why the string reads ``aptitude-wavelength/…``.

Dated to the canonical frequency-naming decision. A mismatch in this string
between client and server means "renegotiate the contract".
"""
