# Pool measurement pin and warm minimum

How an operator pins the attested inference pool's measurement set, re-pins it
when the vendor rebuilds, and gathers the evidence that the pool is actually
warm — ADR-0016 acceptance test **T19**.

## Status: what is decided, and what is not

Read this before you act on any step below. Every procedure here is written
against a design that is **selected but not yet built**.

- **ADR-0016 is ratified as O5**, the vendor-attested confidential pool (owner
  decision 2026-10-20, recorded on
  [#1849](https://github.com/Geoffe-Ga/Creek-Vault/issues/1849)). It is **in
  force since 2026-10-21**, when the **adepthood ADR 0009 amendment** to items 3
  and 4 merged
  ([adepthood#3485](https://github.com/Geoffe-Ga/adepthood/pull/3485)). The
  attesting client that O5 needs is **built on the vault side but not yet live**
  ([#1896](https://github.com/Geoffe-Ga/Creek-Vault/issues/1896), section 4a:
  the sidecar launch, the attestation gate, the closed request shape and the
  vault's own admission; the vendor proxy binary, its digest and the
  attestation-report adapter are owner steps).
  **O3 remains documented**, as the design ADR-0016 Decision 0 keeps for a
  successor, which is why the dormant O3 runbook below is kept rather than
  deleted.
- **The vendor is chosen: Privatemode, operated by Edgeless Systems GmbH from
  Bochum, Germany** (owner decision 2026-10-21,
  `owner:2026-10-21#attested-vendor-and-waivers`, on
  [#1896](https://github.com/Geoffe-Ga/Creek-Vault/issues/1896); recorded in
  the 2026-10-21 amendment to [adepthood ADR 0009](https://github.com/Geoffe-Ga/adepthood/blob/main/docs/adr/0009-privacy-custody-and-inference-architecture.md)). The same decision
  waived Decision 3.3 conditions (c) and (e), each with a named substitute,
  and waived (f) on vendor-asserted evidence (section 3). Where a value is
  still the vendor's to supply, the table cell reads `<to be recorded>`.
- **A bounded pilot budget is authorized** (owner decision 2026-10-21 on
  [#1899](https://github.com/Geoffe-Ga/Creek-Vault/issues/1899), for that
  issue's live measurement run only). It replaces the 2026-10-20 "design and
  measure only" answer for that run. Agent work provisions nothing and spends
  nothing; the first vendor key is a human action (adepthood ADR 0009, "Noted
  2026-10-21").
- **The owner created the pilot key on 2026-10-27** (section 4). It is capped at
  €10/month and expires after one year.
- **Still missing from this page:** procedures for model withdrawal, a vendor
  outage, cap exhaustion and rollback. They are tracked under
  [#1901](https://github.com/Geoffe-Ga/Creek-Vault/issues/1901) and are not
  written yet.
- **Nothing here is a public claim.** Every custody or privacy word on a
  user-facing surface waits for adepthood B24
  ([adepthood#3076](https://github.com/Geoffe-Ga/adepthood/issues/3076)).
- **INTIMATE never reaches the pool**, under either implementation
  (ADR-0016 Decision 5). The `ModelRouter` chokepoint refuses or redirects an
  INTIMATE fragment before any `PoolProvider` is built; the pool's own tier
  refusal is defence in depth only.

### What this page is not

It is not a provisioning script, not a vendor comparison, and not evidence
that the pool is private. It records what was pinned, how to re-pin it, and
which of T19's clauses are satisfied — including the ones that are not.

## 1. What is pinned, and what actually verifies it

A managed vault carries one `00-Creek-Meta`-external model package manifest
(#1855 schema, version 1, **fields unchanged** by ADR-0016 except for the one
optional `embedding` pin ADR-0018 adds), read from the path
in `CREEK_MODEL_PACKAGE_FILE` and settable from no vault config
(`creek_mcp/model_package.py`). Under O5 the operator fills it for a vendor
runtime as follows.

The schema is `extra="forbid"`: the twelve fields below other than
`embedding` are required with **no defaults**, and a manifest missing any one
of them does not load at all. `embedding` is the one optional field (#1904,
ADR-0018); leaving it out is how a manifest says the vendor offers no
attested embedding model, and a managed vault then stays ungrounded. A
manifest that fails to load is not a warning — `configured_manifest` raises
`ModelPackageError`, `pinned_runtime_serves` returns `False`, and
`--check pool` reports `pool-unconfigured` (**exit 30**, section 3), which
looks identical to having configured no pool. Check the manifest first when
that exit appears.

| Manifest field | Under O5 it holds | Verified by |
|---|---|---|
| `schema_version` | Literal `1`. ADR-0016 leaves the #1855 schema unchanged | The schema |
| `runtime_name` | The vendor runtime's name, exactly as its identity listing reports it | The identity digest below |
| `runtime_version` | The exact version the listing reports, which is what the identity digest binds. **Not** the minimum admitted version — that is a separate review-gate record in section 2 ("Minimum runtime version admitted"). `_pinned_version` refuses a range expression or a floating tag, and `pool_identity` hashes this string verbatim into the digest that `pool_identity_matches` compares with `hmac.compare_digest`, so writing the minimum here mismatches and exits 33 for a pool correctly inside the pinned window | The identity digest below |
| `runtime_digest` | The SHA-256 over the pinned measurement bundle (Decision 3.2) | **Nothing in the vault today.** The field's shape is validated; no code reads it. Under the sidecar the admitted measurements are carried in `CREEK_POOL_MEASUREMENTS` instead (section 4a), and the measurement itself is verified inside the vendor's proxy — vendor-asserted |
| `model_name` | The vendor's catalogue model id | The identity listing must offer it |
| `runtime_inventory_digest` | The pool identity digest, defined below | `pool_identity_matches`, before every prompt |
| `model_blob_sha256` | Required by the schema, which ADR-0016 leaves unchanged, so the operator still fills it. No vault-side check consumes it for a pool runtime: `verify_weights` runs where the weights are, which under O5 is inside the vendor's enclave and not ours to run | — |
| `quantization` | Non-empty. **Hard to source for a vendor runtime:** a vendor publishes a catalogue model id, not always its quantization. Take it from the measurement bundle the pin covers, and record the pin's own wording rather than inferring one | The schema (non-empty only) |
| `parameter_count` | Positive integer. **Hard to source:** derive it from the model's published family size, and record where the figure came from in the pin table below | The schema (positive only) |
| `size_bytes` | Positive integer. **Hard to source:** a vendor-hosted model publishes no blob size. Use the upstream open-weights artefact the vendor names; it is not verified vault-side | The schema (positive only) |
| `license_spdx` | An SPDX identifier, pattern-checked. **Hard to source:** the enclave image's licence and the model's licence may differ; this field is the model's | The schema (pattern only) |
| `license_url` | Where that licence is published | — |
| `embedding` | **Optional.** The attested embedding model, as an object of four fields: `model_name` (the vendor's catalogue id, e.g. `qwen3-embedding-4b`), `dimensions` (the vector length the vendor serves it at — take it from the vendor, not from the upstream model card, which may describe a different truncation), `similarity_threshold` (the resonance threshold calibrated for this model, strictly between 0 and 1; MiniLM's `0.75` does not transfer), and `runtime_inventory_digest` (`pool_identity_digest(runtime_name, runtime_version, <embedding model_name>)`). Omit it when the vendor has no attested embedding model | The identity listing must offer the model at that digest before any text is sent; every answer must name the model and have exactly `dimensions` floats per vector |

### The pool identity digest

A pool runtime has no Ollama `/api/tags` manifest digest to report, so
`runtime_inventory_digest` is **defined** for it, without adding a field, as

```text
SHA-256( "creek-pool-identity/1" \n <runtime_name> \n <runtime_version> \n <model_name> )
```

The scheme tag is `POOL_IDENTITY_SCHEME` in
`creek/classify/llm/providers.py`; compute a candidate with
`pool_identity_digest(runtime_name, runtime_version, model_name)` and paste the
lowercase hex result into the manifest. A pool whose listing implies any other
digest is refused **before a prompt is sent**, and a response echoing a
different model is discarded rather than returned.

### What the health check tells you, and what it costs

`python -m creek_mcp.container_health --check pool` reads the pinned destination
(`CREEK_POOL_URL`, Machine environment only) and the identity listing, and
**makes no generation**: a canary on a metered vendor would be a billed call on
every healthcheck, which the no-spend decision rules out. `--check ready` never
consults the pool, and storage-ready implies neither model-ready nor
pool-ready.

| State | Exit code | Means |
|---|---|---|
| `pool-ready` | 0 | The pool offers the pinned model at the pinned identity |
| `pool-unconfigured` | 30 | No manifest, or no `CREEK_POOL_URL` — no network call was made |
| `pool-unreachable` | 31 | The listing did not answer in time, or answered with an error status |
| `pool-model-missing` | 32 | The listing offers no such model |
| `pool-identity-mismatch` | 33 | The listing implies a different identity digest |
| `pool-attestation-failed` | 34 | Sidecar mode only: the sidecar's attestation report does not match the Machine's pin (section 4a). The listing is that report, so nothing is compared until it passes |
| `pool-answer-too-large` | 35 | The listing answered with more than 1 MiB, so the vault stopped reading and discarded it |
| `pool-answer-undecodable` | 36 | The listing answered with something that is not JSON, such as a proxy's error page, whatever its status |

Dial budgets, from `creek/classify/llm/pool_boundary.py`: connect 1 s, request
12 s, no retries, no second destination, and a cancel handle that closes the
socket at the vault's deadline. Exits 31, 33, 35 and 36 are refusals, never a
fallback to another model.

## 2. The pin identity, and the re-pin window

Vendors rebuild their attested images often, so a bare measurement digest would
fail closed every week. Decision 3.2 pins the **publisher** instead and admits
new measurements under a review gate.

Record, per pin:

| Pin field | Value |
|---|---|
| Build signing identity (the Sigstore identity the measurements are published under) | `<to be recorded>` |
| Minimum runtime version admitted | `<to be recorded>` |
| Measurement bundle digest, currently pinned (`runtime_digest`) | `<to be recorded>` |
| Transparency-log entry for that bundle | `<to be recorded>` |
| Who rebuilt that bundle from source, and when (condition (f)) | **Nobody. Unverified — see below** |
| Date pinned, and the reviewer | `<to be recorded>` |

### Re-pin procedure

*Steps 1-2 are the vendor's side plus this page's review gate. Since #1896
the sidecar's attestation gate enforces the minimum version
(`CREEK_POOL_MIN_VERSION`) and admits **at most two** measurements
(`CREEK_POOL_MEASUREMENTS`), which is step 3's window at the attestation layer
(section 4a). The identity digest is still single: a vault admits exactly one
`runtime_inventory_digest`, so a runtime *version* change remains a per-activation
manifest roll (step 4).*

1. **Observe the new measurement.** The vendor publishes a measurement under
   the pinned signing identity at or above the minimum version.
2. **Review it before admitting it.** Record the new bundle digest, its
   transparency-log entry, and — when condition (f) is ever satisfied — who
   rebuilt it from source. A measurement under a different signing identity is
   not a re-pin; it is a new pin and a new review.
3. **Open the dual-serve window.** Set the sidecar policy's `measurements`
   to the pair (old, new) and converge (section 4a); anything outside that pair
   fails closed (exit 34). Close it by setting the new one alone and
   converging again. Because the pin is fleet policy, a Machine not yet
   converged is held by routing as awaiting convergence until the operator's
   batch reaches it — the T26 "a policy flip rejects nothing" property holds
   for the per-activation bundle, **not** for this sidecar pin.
4. **Roll per activation, never fleet-wide.** The identity lives in the
   activation's stored `PoolRuntimeBundle` (`bundle_version`, `pool_url`,
   `manifest_json`, credential — `creek_mcp/provisioning/pool_bundle.py`), and
   `_verify_machine` compares each Machine against **its own activation's**
   stored version. Write the next bundle version, update that Machine's config,
   then verify. A Machine on an older bundle version stays accepted until its
   activation is deliberately rolled, so a re-pin rejects nothing it did not
   roll (T12, T26).
5. **Retire the old identity last.** Only once inventory shows no activation on
   it. Then zero refusals follow.
6. **Record the change** in this page's pin table, with the reviewer and date.

The Machine-side files a roll touches are
`/run/secrets/creek_model_package.json` (the manifest) and
`/run/secrets/creek_pool_key` (the per-activation vendor key). Never paste a
real key value into this page, a commit message, or an issue: record the
vendor's own reference for it instead.

## 3. Decision 3.3: every condition, with a verdict

D05 was written for a runtime we control. Decision 3.3 maps its five
conditions onto a vendor and adds three. **Every row below is the record's
verdict, not evidence.** The owner settled the vendor and the waivers on
2026-10-21 (`owner:2026-10-21#attested-vendor-and-waivers`); the wording below
follows the "Confidential compute (D05)" section of
[adepthood ADR 0009](https://github.com/Geoffe-Ga/adepthood/blob/main/docs/adr/0009-privacy-custody-and-inference-architecture.md). Three conditions are waived and no others: (c) and
(e), which O5 cannot meet by construction, and (f), whose evidence is the
vendor's own. Each waiver is cited with its substitute, because the substitute
is the reason the waiver is defensible.

| Condition | Verdict | Owner gate, if open |
|---|---|---|
| (a) Real hardware | kept | — |
| (b) A vendor attestation chain, not an operator-held key | kept — so ADR-0006's trust-root caveat does not apply | — |
| (c) Nonce freshness | unmet-and-replaced by the vendor's binding of the attested measurement to the live session key; **waived** by the owner on 2026-10-21 | None open. The substitute is load-bearing: the Creek build issue verifies it against the vendor's design, and T18 exercises it |
| (d) User-authorized key release | not applicable — no key is released; the vault sends plaintext it already holds under ADR-0014 | — |
| (e) A hostile-host lab | unmet-and-replaced by vendor negative tests (T18), each of which must refuse with nothing sent; **waived** by the owner on 2026-10-21 | None open. The substitute is load-bearing on the same terms as (c)'s |
| (f) The attested image is open-source and reproducibly built, and the pinned measurement is rebuilt from source before each re-pin | **waived** by the owner on 2026-10-21, accepting vendor-asserted evidence in place of independent verification; still **unverified — vendor-asserted** | None open. The waiver is granted for Privatemode and travels to no other vendor. ADR-0016 states it has **not** verified (f) |
| (g) Written retention terms and rate limits reviewed | unverified here — reviewed under adepthood B11, and not yet captured in the table below | Capture Privatemode's terms in the table below |
| (h) Jurisdiction chosen explicitly | kept — chosen on 2026-10-21: Edgeless Systems GmbH, Bochum, Germany, so the enclave and the party running it sit in the EU | — |

### Condition (f), stated plainly

The exclusion of the vendor and its host from the set of parties that can read
a prompt **rests entirely on condition (f)**, and (f) is unverified. ADR-0016
Decision 3.3 and Decision 3.5 both say so: this record has not verified, for
either candidate, that the attested image is open-source and reproducibly
built, nor that anyone rebuilds the pinned measurement from source before a
re-pin.

On 2026-10-21 the owner **waived** (f) rather than hold the decision for
evidence about another party's build pipeline: vendor-asserted evidence is
accepted in place of independent verification, for Privatemode only. A waiver
of independent verification is not a claim that verification happened, so the
rules below stand unchanged.

Until an independent rebuild is recorded in the pin table above:

- the Options-table cell for who can read under O5 reads **"vendor-asserted"**,
  and so does this runbook;
- no "operator-blind" claim is made anywhere, on any surface, and none would be
  supportable;
- the per-use label stays at the wording in section 5.

### (g) retention and rate limits, and (h) jurisdiction

These are recorded **at vendor selection**, which happened on 2026-10-21.
ADR-0016 Decision 3.3 records, for its two candidates, the shape of what must
be captured:
documented retention of request *metadata* (addresses, timestamps, API key,
request path, method, status, latency) for a bounded period, per-key token
usage kept permanently for billing, and a named operating company in a named
jurisdiction. That is metadata and it is disclosed; it is not journal content,
and it is not nothing. Capture, for Privatemode:

| Item | Value |
|---|---|
| Retention of request metadata, and for how long | `<to be recorded>` |
| Usage records kept for billing, and for how long | `<to be recorded>` |
| Documented cache isolation per key (T5's vendor-side check) | `<to be recorded>` |
| Rate limits, and the error shape when one is hit | `<to be recorded>` |
| Operating company and jurisdiction | Edgeless Systems GmbH, Bochum, Germany (owner decision 2026-10-21) |
| Date the terms were read, and by whom | `<to be recorded>` |
| Added to adepthood's recipient list (B11) | `<to be recorded>` |

A vendor **without per-key caps fails Decision 3.4** and is not selectable; the
owner's 2026-10-20 comment makes that binding at selection.

## 4. Key custody and rotation

Two secrets exist under O5. Neither may ever appear in a log, an error body, a
job record, a commit or this page.

**The organization admin key** creates, updates and deletes per-activation
vendor keys. It is held by the control plane as a declared secret file with its
own alert kinds, and re-issued **only on compromise** (create-then-delete, a
per-activation Machine update). *Built* ([#1930](https://github.com/Geoffe-Ga/Creek-Vault/issues/1930)):
`creek_mcp.provisioning.pool_admin_key` owns its custody. `load_pool_admin_key`
is the one way to the value and raises rather than returning a default, so a
missing, malformed, undated or expired key refuses instead of falling through
to an unauthenticated path. Three alert kinds are registered, each distinct
from `pool_credential_orphan` (which is about a per-activation key, not this
one): `pool_admin_key_unusable`, `pool_admin_key_rejected` and
`pool_admin_key_near_expiry`.

**Declared now, enforced on use.** The rendered Fly pilot config declares
which regime it is in and defaults to **not in use**: `CREEK_POOL_ADMIN_KEY_IN_USE = "0"`, no
`CREEK_POOL_ADMIN_KEY_B64` secret, nothing for the bootstrap to normalize and
nothing that can refuse. That holds only while nothing contradicts it. A Machine
that declares no key in use but carries an expiry for one, or a file at the
key's path, refuses as `pool-admin-key-undeclared` (#1946). Rendering with `--pool-admin-key-expires-at <instant>`
switches the config into the in-use regime, which appends the
`CREEK_POOL_ADMIN_KEY_B64` `[[files]]` entry at
`/run/secrets/creek_pool_admin_key` — the root bootstrap then normalizes it to
mode 0400 — and makes every refusal below binding. The environment-variable
form of the secret is refused in **both** regimes. The deploy authorization
names the regime too (`pool_admin_key_in_use`), so a redeploy that forgets
`--pool-admin-key-expires-at` is refused instead of quietly unmounting the key.

The default matters. A `[[files]]` entry makes its Fly secret mandatory at
deploy time, so declaring the admin key unconditionally would mean an operator
had to invent a placeholder credential to boot a pilot that consumes no admin
key — and a placeholder that satisfied the format check would make
`pool-admin-key-ready` meaningless. The custody path is therefore in place
*before* the first key exists, which is what was asked for, without making
today's pilot undeployable.

**The pilot key, created 2026-10-27.** The owner created the Privatemode
account and one pilot key, capped at €10/month and expiring after one year.
Privatemode keys are created and managed only in its web portal, so every human
step of the key's life is the owner's: Geoff holds the key and does its
creation, rotation, revocation and cleanup. Agent work never holds the value.

**Why the control plane keeps the value in full, not a hash or a handle:** the
vendor's Admin API identifies a key *by its own value*, so the `update` that
resets a cap, the `update` that extends an expiry and the `delete` that revokes
on deletion each present the full key value. A digest cannot be presented, and
the API offers no key id or prefix a caller may substitute. That is also why
this credential is more dangerous than a per-activation one: it carries no cap
and no activation binding, so it can re-cap, mint or delete every vault's key.

**Custody verdicts** (`pool_admin_key.PoolAdminKeyStatus`, content-free codes
only — never the value, its length or a digest). The "Raised by" column is not
decoration: only some of these are reachable at startup, and a table that
implied otherwise would be the same kind of false claim #1930 was filed over.

| Verdict | Exit code | Raised by | Means |
|---|---|---|---|
| `pool-admin-key-ready` | 0 | Startup, `load_pool_admin_key` | In use, present, owner-only, well-formed, in date |
| `pool-admin-key-not-in-use` | 0 | Startup, `load_pool_admin_key` | The config declares no admin key, or declares nothing at all, and the Machine carries no sign of one. Today's default. Not a refusal at startup; the loader still refuses to hand over a value |
| `pool-admin-key-near-expiry` | 0 | Startup, `load_pool_admin_key` | Usable, inside 15 days of the declared expiry. Not a refusal: the key still works |
| `pool-admin-key-missing` | 40 | Startup (narrow), `load_pool_admin_key` | In use and no secret file. At startup `prepare_runtime_paths` normally refuses first with the generic exit `2`, because it lists the file before custody is verified; this code is what remains when the file goes missing after that |
| `pool-admin-key-malformed` | 41 | Startup, `load_pool_admin_key` | Not a bearer credential, or not owner-only |
| `pool-admin-key-rejected` | 42 | **Runtime only** | The vendor answered 401/403; the body is never read. Never raised at startup, which makes no vendor call |
| `pool-admin-key-undeclared` | 43 | Startup, `load_pool_admin_key` | A **garbled** `CREEK_POOL_ADMIN_KEY_IN_USE` (anything but `0` or `1`), or a missing, unparseable or timezone-naive `CREEK_POOL_ADMIN_KEY_EXPIRES_AT` while in use. Also a key declared *not* in use on a Machine that carries an expiry or the key file. An **absent** in-use flag with neither is *not* this: it reads as `not-in-use` and proceeds |
| `pool-admin-key-expired` | 44 | Startup, `load_pool_admin_key` | The declared expiry has passed |

Codes start at 40 so none can be confused with `--check pool`'s `30`
(`pool-unconfigured`), which means "no pool at all" rather than "a pool with no
usable admin key". Every verdict that lets the control plane run is `0`: a
working key must never stop it, so the signal for those is the printed status
string, not the exit code. The expiry is **declared** by the operator, not
discovered: no vendor call is authorized, so the key's own expiry is recorded
in the Machine's non-secret `[env]` beside the secret. An undeclared expiry
refuses, because a key nobody dated expires unnoticed.

**Alerting is registered, not yet emitted.** The three alert kinds exist in the
closed `AlertKind` vocabulary, and each verdict maps onto one, but **no
production path emits them**: a near-expiry verdict today is *recorded* on
stderr at startup and **not delivered** to anyone. One gate stands in the way,
and it is not this page's to clear: the periodic re-check belongs to the
attesting provider's fleet-report pass
([#1896](https://github.com/Geoffe-Ga/Creek-Vault/issues/1896)) — a control
plane boots once and runs for months, so a startup-only check cannot warn
about an expiry that arrives later. Until #1896 wires it, near-expiry is
**not** an early warning, and this page does not pretend it is.

The receiving end is already open. Adepthood's alert receiver enforces its
*own* closed kind list, and since
[adepthood#3646](https://github.com/Geoffe-Ga/adepthood/pull/3646) that list
has admitted the three admin-key kinds and `pool_credential_orphan`.
[adepthood#4093](https://github.com/Geoffe-Ga/adepthood/pull/4093) added the
two newer kinds, `pool_min_below_one` (#1931) and `runtime_secret_unreadable`
(#1919), and was live before Creek could raise either. A payload naming any
kind the receiver does not know is refused whole with `400`.
`HttpFleetAlertSink` does not retry a `400` and raises `AlertDeliveryError`,
and the R2-4 alert relay
([#1999](https://github.com/Geoffe-Ga/Creek-Vault/issues/1999)) contains it:
routing keeps running, the undelivered counts stay owed and are retried with
backoff, and new activations are refused until a delivery succeeds (see the
[managed-vault pilot runbook](managed-vault-fly-pilot.md#4-configure-reporting-and-alert-delivery)).
Every retry of an unknown kind is refused again, so it would keep admission
closed, and hold back the other counts owed in the same batch, until Adepthood
admits it. The standing rule is therefore **receiver first**: a new alert kind
ships to Adepthood's receiver, then to Creek.

*Also not built here:* the vendor calls themselves — the `update` that resets
a cap, the in-place expiry extension and the create-then-delete re-issue — which
are #1896's and cannot be written before the vendor adapter exists. This page
records custody, not lifecycle.

**One vendor key per activation**, kept in full in the encrypted bundle because
the vendor's update and delete calls require the value
(`PoolCredentialKind.VENDOR_KEY`, installed at `/run/secrets/creek_pool_key`).
It is an unbound bearer: copied out of a Machine config it works from anywhere
until its cap is spent, which is why the cap — not the network — is the brake.

| Lifecycle step | Rule | Where it lives |
|---|---|---|
| Size the caps | `tokens spent so far + monthly cap × measured tokens per reflection × 2`, independently per direction | `size_pool_caps` / `pool_cap_tokens` |
| Which measurement may price a cap | Only provider-reported counts. A `byte_upper_bound` is a bound on bytes; `unreported` and `not_measured` are absences. Each refuses with `ValueError` | `measured_reflection_tokens` |
| Reset | By the vendor's update call, on adepthood's calendar month | Not built. #1900 merged carrying `expires_at` in the bundle, not the vendor calls that reset or extend it |
| Expiry | Extended **in place** every 15 days for 30, so one missed cycle is survivable | `PoolCredential.expires_at` holds the date; nothing extends it yet (see Reset) |
| Re-issue | Create-then-delete, only on compromise. A roll *is* this re-issue: every roll revokes the credential it replaced, because `issue` always mints; an issuer that hands the old credential back is refused before anything is written ([#1917](https://github.com/Geoffe-Ga/Creek-Vault/issues/1917)) | `roll_pool_bundle`; the vendor calls themselves are not built (see Reset) |
| Superseded key | Recorded as a **pending revocation** in the same atomic write that stores the new bundle, cleared only once the vendor confirms it dead, so a vendor outage or a crash mid-roll leaves it owed rather than stranded ([#1918](https://github.com/Geoffe-Ga/Creek-Vault/issues/1918)) | `roll_pool_bundle`, `retry_pending_revocations` |
| Revoke | At deletion, confirmed **before** the content-free receipt is issued; the issuer raises rather than returns on an unconfirmed revocation. Deletion revokes every pending revocation first, under the same rule, and the issuer's revoke must be idempotent | `PoolBundleIssuer.revoke` |
| Reconcile | A surviving credential is an orphan in the fleet report (`pool_credential_orphan`). A pending revocation is reported as `pending_revocation` from the first pass and raises `pool_credential_orphan` once it is `stuck_deletion_seconds` old; more live vendor credentials under one allocation than one plus its pending revocations is a `duplicate_resource` | `AlertKind`, `FleetReconciler` |

### A roll whose revocation did not confirm

A roll writes the new bundle and the old credential's pending revocation in one
atomic write, then asks the vendor to delete the old key. When that delete is
unconfirmed — a vendor 5xx, a timeout, or the process dying — the roll raises,
the new bundle stays stored, and the old key stays **owed**: its value is kept
inside the encrypted record, never in a log, an alert or the report, which carry
only the activation's allocation id, the obligation's age and a count. Nothing
is made non-fatal and nothing is forgotten.

Recovery is a retry, from the process that holds the pool issuer (the
provisioning worker; the fleet report holds no revocation authority and calls
no delete):

1. `retry_pending_revocations(<activation>)` revokes every owed key and clears
   each one as the vendor confirms it. A second outage raises again and leaves
   the key owed.
2. The next roll of that activation retries first and **refuses to mint** while
   any revocation is still owed, so at most one superseded key is ever live.
3. Deleting the allocation revokes every owed key before the current one, and
   writes no tombstone while any is unconfirmed.

When the fleet report lists a `pending_revocation` divergence, the old key is
still spendable up to its cap. Under the `stuck_deletion_seconds` bound it is
the normal window a retry closes; past it the report raises
`pool_credential_orphan` for that allocation, and the response is the retry
above once the vendor's admin API answers. If the vendor refuses the retry
indefinitely, revoke the key by hand in the vendor's portal (only the vendor's
own reference for it belongs in any note), then run the retry, which then
confirms against a key that is already dead.

*Not wired yet.* No production pool issuer exists (#1896), so nothing calls a
roll today, and the operator fleet CLI is not yet given a pending-revocation
source: wiring one is #1896's, together with the vendor's key listing. Once
raised, the alert is deliverable: adepthood's receiver admits
`pool_credential_orphan` (see Alerting above).

An exhausted cap answers `insufficient_quota` (429, non-transient). The
contract maps it to `temporarily_unavailable` so the vault refuses rather than
spending on, because retrying cannot clear it. **In sidecar mode this is
built** (#1896): `creek.classify.llm.pool_attested` reads only a 429's error
code, raises `PoolQuotaExhaustedError` for `insufficient_quota` (a plain
refusal, so the route answers `temporarily_unavailable`) and
`PoolVendorRateLimitedError` for any other 429 (`rate_limited`). The O3 path's
`_pool_status_error` still reads no body and collapses every 429 to
`ProviderRateLimitError`. The **bench** client classifies the two codes apart
([#1892](https://github.com/Geoffe-Ga/Creek-Vault/issues/1892)):
`BenchPoolClient._refuse_admission` raises `PoolQuotaExhaustedError` on
`insufficient_quota`, which is a member of the bench's closed `Outcome`
vocabulary. That is measurement, not the refusal contract. A control plane that is down when a key
expires leaves that vault `temporarily_unavailable` until it returns — fail
closed, accepted.

## 4a. The attesting sidecar (#1896)

Privatemode ships its attesting client for Python callers as a proxy, so under
O5 it runs as a **loopback sidecar** beside the vault: the vault dials only
`http://127.0.0.1:<port>` (in this mode `pool_destination` refuses any other
destination, `localhost` included), and the sidecar alone dials the vendor.

### What runs where

| Piece | Where | What enforces it |
|---|---|---|
| The proxy binary | `/opt/creek-pool-sidecar/privatemode-proxy` in the vault image | The replay bootstrap hashes it and starts it only when its SHA-256 equals `CREEK_POOL_SIDECAR_SHA256`; otherwise it records `binary_unpinned` and the pool fails closed |
| The proxy's user | uid/gid `10002`, neither root nor the vault's `10001` | `start_pool_sidecar` |
| The vendor key | `/run/secrets/creek_pool_key`, normalized to the proxy's user, mode `0400`, in sidecar mode | The proxy is told the file's path (`--api-key=@…`) and reads it itself. The key is never on a command line, which every user on the Machine can list, nor in an environment. The vault's own user has no read access to the file |
| What the proxy listens on | `127.0.0.1` only (`--listen-address`); its own default is every address | `sidecar_argv` |
| The proxy's manifest log | `/run/creek-pool-sidecar`, the proxy user's own, mode `0700` | `start_pool_sidecar` |
| The proxy's output | Discarded | Creek does not vouch that a vendor log line is content-free |
| The pin | Machine `env`, from the fleet policy's `PoolSidecarPolicy` | `_verify_machine` compares `env` exactly, so a Machine missing the sidecar or pinned otherwise is held for the operator's converge |

The pin's Machine environment keys: `CREEK_POOL_VENDOR=privatemode`,
`CREEK_POOL_SIDECAR_IMAGE` (the vendor image, digest form only),
`CREEK_POOL_SIDECAR_SHA256`, `CREEK_POOL_SIDECAR_PORT`, `CREEK_POOL_EGRESS`
(one `host:port`, no IP literal), `CREEK_POOL_SIGNING_IDENTITY`,
`CREEK_POOL_MIN_VERSION`, `CREEK_POOL_MEASUREMENTS` (one or two SHA-256) and
`CREEK_POOL_RATE_PER_HOUR`. The activation's own `CREEK_POOL_URL` must be the
sidecar's loopback address on that port.

### Before every content dial

1. **The closed request shape** (Decision 1 item 4). `intimate` and unknown
   tiers, a client-chosen `model`, sampling, cache and adapter fields, unknown
   fields, a prompt over 4,096 tokens, a body over 1 MiB and a `deadline_ms`
   outside 1–12,000 are each refused with a content-free 4xx reason. No
   cache-control field is sent.
2. **Admission** (Decision 1 item 8): at most 2 generations in flight per
   vault and 60 an hour by default, refused at once as `rate_limited`.
3. **Attestation** (T18): the sidecar's report at `/creek/v1/attestation` must
   say `verified`, over `attested_tls`, under the pinned signing identity, for
   a pinned measurement, with a transparency-log entry, at or above the
   minimum version, through the pinned egress. Anything else — or no report —
   sends nothing.
4. **The dial**: an OpenAI-compatible chat completion carrying the pinned
   model, the messages and `max_tokens` only; the random request id in a
   header is the only correlation key.

**Embeddings are gated the same way** (ADR-0018). Each grounding batch reads
the attestation report again immediately before it is sent, and a report off
the pin sends no text: the pass ends ungrounded. A matching batch goes out as
`model` and `input` only. The tier has already been enforced per item at the
chokepoint, and the vendor has no field for it or for `deadline_ms`.

### What is tested, and what is vendor-asserted

The tests (`tests/test_pool_attested_sidecar.py`) drive every refusal above
against a fake sidecar and prove nothing reaches the chat endpoint. They do
**not** test the vendor's proxy. That its report is true — the hardware quote,
the measurement, the Sigstore signature, the transparency-log inclusion, and
the binding of the attested measurement to the live session key that
substitutes for D05 (c) — is **vendor-asserted**, and (f) remains waived, not
verified.

### Owner steps before the sidecar is enabled

Nothing below has been done; each is a human step with Geoff as the named owner
(release decisions 2026-10-27, OPS). Until all are done no fleet policy sets
`PoolSidecarPolicy`, so no vault is in sidecar mode.

| Step | Why it is a human step |
|---|---|
| Choose the proxy image and record its digest (`image`), then build the vault image with the binary at the path above and record its SHA-256 (`binary_sha256`) | The vendor's registry and documentation were not reachable from the agent's container |
| Start that image once and confirm its flags: `--port`, `--listen-address`, `--api-key=@<file>`, `--api-key-fallback=always` and `--workspace`, and that it listens on loopback only | The flags follow the vendor's configuration page as of 2026-12-31 (since v1.65 the proxy does not start without `--api-key`). Nobody has started the proxy with them, because that needs a key. An unknown flag stops it and the pool fails closed; a proxy listening beyond loopback would let other machines on the organization's private network spend the key, so **loopback-only is a precondition** |
| Serve the attestation report contract above from the proxy's verification result, natively or through a thin adapter | The proxy's own status surface is not documented here; until a sidecar answers `/creek/v1/attestation`, every pool request is refused |
| Create one key per activation in the Privatemode portal (€10/month cost cap, 1-year expiry, per R4-1 and R4-3) and hand it to the control plane | Privatemode documents no key-management API. Activation status while the key is pending: the vault runs pool-free, so a reflection is refused, never routed elsewhere |
| Delete that key in the portal at deletion | Same. The deletion receipt must not claim revocation until the owner confirms it |

Wiring a `PoolBundleIssuer` that accepts the owner's per-activation key, and
delivery of the vault-side alert kinds below to the control plane, are not
built. The usage alert at €5 (R4-2) is built as local metering (below); until
an operator pins the vendor's prices it reports tokens only and raises no
alert.

### Content-free telemetry and alert kinds

Each pool call writes one JSON record to the `creek.pool` logger: `event`,
`outcome`, `request_id`, `latency_ms`, and where they apply a closed `detail`
(the attestation verdict, the admission limit or the closed-shape reason),
`alert`, `input_tokens` and `output_tokens`. Five alert kinds are registered in
`AlertKind` and named in those records — `pool_attestation_failed`,
`pool_credential_rejected` (a vendor 401/403), `pool_admission_refused`,
`pool_vendor_rate_limited` and `pool_quota_exhausted`. Each named alert is
also owed in the vault's on-volume outbox. The control plane's fleet pass
pulls it from there and delivers it through the fleet-alert channel (#2049),
whose receiver already admits all five (adepthood#3646). What each alert asks
the operator to do is in the
[managed-vault pilot runbook](managed-vault-fly-pilot.md#vault-side-alerts-2049).

### Spend metering and the €5 alert (R4-2, #2007)

Privatemode sends no usage alert of its own, and no vendor usage API is read.
The owner's decision on 2026-11-01 (on
[#2007](https://github.com/Geoffe-Ga/Creek-Vault/issues/2007)) is to **meter
locally**: count the tokens Creek sends through the pool, price them at the
vendor's documented rate, and alert at €5, half of the key's €10 monthly cap
(R4-1, R4-2).

**What is counted.** Every generation and embeddings call passes through
`creek/classify/llm/pool_boundary.py`, which hands it to
`creek/classify/llm/pool_meter.py`. The meter is vendor-neutral: it reads the
OpenAI-compatible `usage` block (`prompt_tokens` and `completion_tokens`; an
embeddings answer reports `prompt_tokens`, booked as embedding tokens) and
books it to the vendor the Machine environment names (`CREEK_POOL_VENDOR`, or
`creek` for the Creek-run pool) and the model the request named.

- A reported count is taken as reported.
- An answer with no usable count is **estimated from bytes**, one token per
  byte of the compact JSON request or answer. A byte-level BPE token covers
  at least one byte, so that is a ceiling, not a guess. The call is counted
  in `estimated_calls`.
- A dial that sent its body but got no answer, for example cancelled at the
  deadline, may still be billed. It is counted as an estimate: the request's
  byte bound plus its `max_tokens`, or 1,024 completion tokens when it named
  none.
- A vendor refusal (any non-200 answer) bills nothing and is not counted. A
  dial that never connected sent nothing and is not counted. The identity
  listing and the attestation report are not content calls and are not counted.

Every prompt token is priced at the full prompt rate, even where the vendor
publishes a cheaper cached-input rate. The vault sends no cache field, and
over-counting is the safe direction for a brake.

**Where it lives.** One ledger per vault, at
`00-Creek-Meta/pool/spend-ledger.json` on the vault's own volume, so each
activation key has its own count. It is written atomically under a
cross-process lock and survives a restart. It holds only the UTC calendar month,
per-vendor and per-model token and call counts, and the month's alert latch.
It never holds a prompt, an answer, a request id or a key. The first call
of a new UTC month starts the count at zero and re-arms the alert. A ledger
that cannot be read is reported as `ledger-unreadable` and left in place. It
is never reset to zero. The vendor's own reset boundary is not documented
here, so near the turn of a month the two counts can differ.

A whole-vault purge sweeps this ledger with the rest of `00-Creek-Meta/`. A
purge in mid-month therefore restarts the local count. The vendor's cap is
unaffected.

**Pinning prices.** Prices are configuration, not code. They live in
`creek/classify/llm/pool_prices.json`, which ships in the image. Change it in a
reviewed PR, never on a Machine. The shipped Privatemode entry reads
`"status": "operator_must_fill"` with no models: this change was written
without access to the vendor's published prices, so none was entered. To pin
them, read the vendor's current price page and replace the entry:

```json
"privatemode": {
  "status": "pinned",
  "currency": "EUR",
  "source_url": "https://<the vendor's price page>",
  "read_on": "<the date you read it, YYYY-MM-DD>",
  "monthly_cap": "10.00",
  "alert_fraction": "0.5",
  "models": {
    "<pinned chat model id>": {
      "prompt_per_million": "<EUR per 1M prompt tokens>",
      "completion_per_million": "<EUR per 1M completion tokens>",
      "cached_prompt_per_million": "<EUR, if the vendor lists one, else omit>"
    },
    "<pinned embedding model id>": {
      "embedding_per_million": "<EUR per 1M embedded tokens>"
    }
  }
}
```

Each model the vault dials needs an entry, keyed by the exact model id it
sends. A pinned entry without `source_url` (https only), `read_on` or at least
one model is refused, and so is an `operator_must_fill` entry that lists
models. Amounts are exact decimals. `monthly_cap` and `alert_fraction` default
to €10 and 0.5 when omitted. Moving to another vendor means adding that
vendor's entry, under the id `CREEK_POOL_VENDOR` names. No code changes.

**Reading spend.** `python -m creek_mcp.container_health --check pool` prints its state line
and then one `pool-spend` line per vendor metered this month. The exit code is
still the probe's own. For example:

```text
pool-ready
pool-spend vendor=privatemode month=2026-11 state=price-unpinned prompt_tokens=48210 completion_tokens=9120 embedding_tokens=301442 calls=212 estimated_calls=0
```

Once prices are pinned, the line ends with
`spend=<EUR, rounded up> threshold=5.00 cap=10.00 currency=EUR`. A vault that
has not dialled this month prints `pool-spend month=<month> state=no-usage`.

If prices are pinned but one of the month's counted models is not priced (a new
model id the vendor started serving, say, or an embeddings model nobody pinned
yet), the line is `price-partial`. The priced models still add up to a figure,
but it is printed as `spend_lower_bound=`, never `spend=`, because the
unpriced tokens can only add to the bill. The line then names the models to
pin (#2052):

```text
pool-spend vendor=privatemode month=2026-11 state=price-partial prompt_tokens=6000011 completion_tokens=20 embedding_tokens=0 calls=3 estimated_calls=0 spend_lower_bound=6.00 threshold=5.00 cap=10.00 currency=EUR threshold_reached=yes unpriced_models=1 unpriced_model_ids=<model-id>
```

To clear it, add each named id to the vendor's `models` in a reviewed PR.
`threshold_reached` compares the exact lower bound, not the rounded one, with
the line.

| State | Means |
|---|---|
| `no-usage` | No pool call has been metered this UTC month |
| `under-threshold` | Priced, and below `monthly_cap × alert_fraction` |
| `threshold-reached` | Priced, and at or above that line; the month's alert has been raised |
| `price-partial` | Some counted models are priced and some are not (no entry, or no price for a direction they were counted in). The priced spend is reported as `spend_lower_bound`, never as a total, with the unpriced model count and ids. The alert fires if the lower bound alone reaches the line |
| `price-unpinned` | Tokens only. The vendor is not pinned, or none of its counted models has a usable price. No € figure and no alert |
| `price-table-invalid` | The shipped table failed validation; no € figure and no alert |
| `ledger-unreadable` | The ledger exists but cannot be read; it is not overwritten |

**The alert.** The first metered call that takes the month's spend to at least
`monthly_cap × alert_fraction` (€5.00 by default, compared exactly) writes one
`creek.pool` record:
`{"event": "pool_spend", "alert": "monthly_budget_departure", "component": "pool", "vendor": ..., "month": ..., "spend": ..., "threshold": ..., "cap": ..., "currency": ...}`.
That happens once per month per vault, and the latch in the ledger means a
restart does not repeat it. On a `price-partial` month the record fires when
the lower bound reaches the line, and it reads differently. `spend` is
replaced by `"spend_lower_bound"`, and it adds `"price_state": "price-partial"`,
`"unpriced_models": <count>` and `"unpriced_model_ids": [...]`. Model ids are
closed identifiers, not content. Pinning the missing model later in the month
does not raise a second alert. The kind is the existing `monthly_budget_departure`, which adepthood's
receiver already admits, so no receiver change is needed. `component: "pool"`
distinguishes it from the fleet's Fly budget. Like the five kinds above, it is
**named in the vault's log and not yet delivered to the control plane**. Until
it is, watch the vault's log stream or run `--check pool`. While prices are
unpinned the meter writes one `{"event": "pool_spend", "status":
"price_unpinned"}` record per process instead. A `price-partial` month writes
`{"event": "pool_spend", "status": "price_partial", "unpriced_models": ...,
"unpriced_model_ids": [...]}`, once per process for each new set of unpriced
models. A ledger write that fails is
logged as `meter_unavailable` and never fails the reflection.

## 5. The per-use label, and the standing bar

The per-use label wording, per Decision 3.3:

```text
processed in an attested private enclave run by <vendor>; not stored
```

No stronger word than that, and no "operator-blind" claim of any kind, until
adepthood B24 certifies the copy — and, for the exclusion the label implies,
not before condition (f) has evidence. "Not stored" is a statement about
prompt and response content, not about the vendor's disclosed metadata
retention in section 3 (g).

## 6. T19: the warm minimum, and the evidence it needs

> **T19** (R1, D2.4, D3): the scaling policy refuses a minimum of zero; after
> #1850's idle sweep the first reflection shows no load or download event and
> its p95 equals the warm p95 within measurement noise; the fleet report raises
> `pool_min_below_one`.

Status, clause by clause, at this commit:

| Clause | Under O5 it means | Status |
|---|---|---|
| The scaling policy refuses a minimum of zero | There is no Creek-run engine host to scale. Residency is the vendor's property, asserted in its documentation and bounded by the contract's "a vendor outage is a refusal, never a fallback". The O3 policy that refuses a minimum of zero is dormant (section 7) | **Not met, and not implementable vault-side.** The vendor is chosen; what replaces it is the documented-residency row below plus the measured equivalence |
| The first reflection after idle shows no load or download event | The attested channel gives the vault no engine-level telemetry, and no catalogue in ADR-0016's sources documents a load or download event, so unless the chosen vendor publishes one this clause has no observable signal under O5. The substitute is weaker and is recorded as such: latency equivalence below, plus the vendor's written residency terms | **Not met.** Needs Privatemode's written residency terms and the live run ([#1899](https://github.com/Geoffe-Ga/Creek-Vault/issues/1899)) |
| Its p95 equals the warm p95 within measurement noise | The harness's `idle` sweep (`--idle-cycles`, `--idle-seconds`) reports a `resume` phase in `per_sweep.idle.per_phase` — only `resume`, since `_idle` runs no warm trial — and the warm p95 comes from the `cold_warm` sweep, at `per_sweep.cold_warm.per_phase.warm.latency.p95_s`; the two are compared | **Not met, but no longer blocked on the harness.** Pool mode has landed ([#1892](https://github.com/Geoffe-Ga/Creek-Vault/issues/1892), closed): `--pool-url`, `--pool-identity` and `--pool-vendor` drive the real pool client through the same sweeps, hermetic against an in-process fake unless the run is live. What remains is the live run itself ([#1899](https://github.com/Geoffe-Ga/Creek-Vault/issues/1899)); its budget is authorized and the owner created the pilot key on 2026-10-27 |
| The fleet report raises `pool_min_below_one` | Hermetic: the alert kind is in the closed `AlertKind` vocabulary and the report raises it when a warm minimum reads below one | **Not met, though the alert half is built.** `pool_min_below_one` is registered in `AlertKind` ([#1931](https://github.com/Geoffe-Ga/Creek-Vault/issues/1931)) and the fleet report raises it when the policy file's `[usage]` table declares `pool_min_residency = 0`. Under O5 that figure is what the vendor declares, copied in by the operator: the vault cannot observe residency, so neither the alert nor its silence proves the vendor's engine is warm. No minimum is declared today, and declaring one needs Privatemode's written residency terms, as the second row does |

### The procedure, for when those gates clear

Run this only under the bounded pilot budget the owner authorized on
[#1899](https://github.com/Geoffe-Ga/Creek-Vault/issues/1899), with the key the
owner holds. Then, from a vault-shaped allocation:

1. Confirm the pin: `python -m creek_mcp.container_health --check pool`
   exits 0. (There is no `creek-container-health` console script; the name is
   only the parser's `prog`.)
2. Run the harness in pool mode with both the `cold_warm` and `idle` sweeps in
   the same run, so the two phases share one harness and one endpoint, and
   give at least one idle cycle an `--idle-seconds` exceeding the vendor's
   documented idle behaviour. There is no separate "warm sweep" flag: the warm
   phase is produced by `cold_warm`.
3. Read `per_sweep.idle.per_phase.resume.latency.p95_s` against
   `per_sweep.cold_warm.per_phase.warm.latency.p95_s`. The field is `p95_s`,
   not `p95`. Equal within measurement noise is the evidence; a `resume` p95
   materially above `warm` is a cold start by another name, and T19 fails.
4. Attach the content-free report, the measured
   `tokens_per_reflection` block, and the vendor's written residency and rate
   terms to the ratification comment. **No cohort is admitted on a budget that
   was not measured.**
5. Record the outcome in the pin table in section 2, with the date and the
   reviewer.

Report fields and flags are documented in [bench.md](bench.md).

## 7. The O3 engine-host runbook, dormant

Kept, not deleted: ADR-0016 Decision 0 keeps **O3 designed and priced as the
successor** once volume nears the break-even, and Decision 3.5
mitigates vendor dependency on the contract being portable between the two.
Nothing in this section is live. If O3 is built, these become requirements and
the acceptance tests below become live again.

### Dormant acceptance tests

| Test | Why it is dormant under O5 |
|---|---|
| **T4** content canary | There is no Creek-run gateway, engine log, captured process output, `/dev/shm` entry or pool host to sweep |
| **T17** Flycast egress | There is no Flycast address: the vault dials the vendor over the public internet inside the attestation-bound channel (the R7 deviation the owner accepted) |
| **T22** scale-out | There is no engine host to add |
| **T25** KV-pool scrub | There is no engine process to hook a shutdown handler onto |

T24 (binding and reachability) is likewise not applicable under O5, per the
sub-issue cut table on #1849. T5 survives as a **vendor-side** check recorded
with the vendor's documentation.

### What O3 would require

- **Engine image, pinned by digest** to a vLLM release where
  `--enable-log-requests` defaults to **off**. `--enable-log-outputs` is never
  set. `VLLM_LOGGING_LEVEL` is pinned at `INFO` or above as defence in depth,
  because with request logging on, prompt inputs are logged at `DEBUG`.
  `VLLM_NO_USAGE_STATS=1`.
- **No offload, no cross-tenant cache**: `--swap-space 0`, no
  `--cpu-offload-gb`, `--no-enable-prefix-caching` (vLLM enables prefix caching
  by default on V1 for supported models), speculative decoding off, no LoRA
  adapters, no KV cache offloaded to disk.
- **Process hardening**: `prctl(PR_SET_DUMPABLE, 0)` in both the gateway and
  the engine, which also blocks `ptrace` and `/proc/<pid>/mem`. No
  error-reporting SDK and no traceback-with-locals formatter. Upstream error
  bodies are mapped to outcome codes, never relayed or logged, because a vLLM
  422 echoes the submitted field.
- **Weights verified at start** via `model_package.verify_weights`, against the
  manifest's `model_blob_sha256`. That field covers exactly one file, so a
  sharded model ships as **one packed archive** verified before unpacking.
- **Network**: a WireGuard peer created on the `creek-pool` network — a
  GraphQL operation needing its own scoped token, which the driver's deploy
  token is not shown to permit — with persistent keepalive, the peer key at
  mode 0400 on the host, rotated on a schedule and on any host change, and a
  host firewall admitting only the gateway Machines' private addresses. Vaults
  reach the gateway over a Flycast address allocated on each vault's own
  network.
- **Scaling**: warm minimum one engine host, **never zero**; scale-out adds a
  host automatically through the provider's API when p95 queue wait exceeds the
  alert threshold over the window; scale-in never drops below one. Fly's
  metrics autoscaler covers Fly Machines only, so it does not scale an off-Fly
  host.
- **Residual risks that no container host closes**: host swap and host core
  capture. A tenant cannot set `swapoff` or `kernel.core_pattern`, and a piped
  core pattern ignores `RLIMIT_CORE`. These close only on a VM or bare metal.
  Single-tenancy while a pod runs is not dedicated hardware.
- **Honest limit, if O3 ships**: while a request runs the Creek operator can
  read it on the gateway and on the engine host, the host's provider can read
  it on their hardware, and Fly can read it on the gateway Machine. Nothing is
  stored. The host provider is a new processor and goes on adepthood's
  recipient list before any cohort.

## Sources

- [ADR-0016](architecture/ADR/0016-shared-confidential-warm-inference-pool.md)
  — Decision 1 (the pool contract), Decision 2 (O3), Decision 3 (O5),
  Decision 4 (spend), Decision 5 (INTIMATE), Decision 7 (measurement), and the
  acceptance-test table.
- Owner ratification and the sub-issue cut table: comments on
  [#1849](https://github.com/Geoffe-Ga/Creek-Vault/issues/1849).
- Code this page quotes: `creek/classify/llm/pool_boundary.py`,
  `creek/classify/llm/pool_meter.py`, `creek/classify/llm/pool_prices.py`,
  `creek/classify/llm/providers.py` (`POOL_IDENTITY_SCHEME`,
  `pool_identity_digest`, `pool_identity_matches`, `PoolProvider`),
  `creek_mcp/model_pin.py`, `creek_mcp/model_package.py`,
  `creek_mcp/container_health.py`, `creek_mcp/provisioning/pool_bundle.py`,
  `creek_mcp/provisioning/budget.py`.
- Operator context: [managed-vault-fly-pilot.md](managed-vault-fly-pilot.md),
  [container-runtime.md](container-runtime.md), [bench.md](bench.md).
