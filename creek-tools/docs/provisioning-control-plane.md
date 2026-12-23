# Provisioning control plane

ADR-0013 separates a small authenticated control plane from every single-vault
runtime. The API commits idempotency and queue state to SQLite and returns a job
handle immediately; provider work never runs in the API process.

Provisioning contract 2.0 implements the honest ordinary-Fly custody boundary
ratified in
[ADR-0014](architecture/ADR/0014-provider-managed-custody-for-ordinary-fly.md).
Fly supplies storage encryption and restart-time unlock; Fly and a sufficiently
privileged Creek operator can read mounted bytes. The service requests no
passphrase or recovery key, makes no no-escrow claim, and does not admit
INTIMATE content. An ordinary Fly Machine does not advertise INTIMATE.

## Serve the API

Create a durable database location and a mounted consumer registry. Bearer
values below are placeholders, never production credentials.

```console
mkdir -p ./provisioning-state ./run-secrets
printf 'adepthood=<strong-mounted-token>\n' > ./run-secrets/consumer_tokens
chmod 0400 ./run-secrets/consumer_tokens
creek-provisioning-api \
  --database ./provisioning-state/jobs.sqlite3 \
  --consumer-tokens-file ./run-secrets/consumer_tokens \
  --maximum-live-allocations 5 \
  --host 127.0.0.1 --port 8830
```

A routable bind requires `--tls-cert` and `--tls-key`. Back up the SQLite file
with its filesystem's atomic snapshot mechanism; it contains job and provider
allocation identifiers, but no plaintext provider token, consumer credential,
recovery material, key material, or corpus content.

The production CLI defaults to a five-live-allocation admission cap; the Fly
pilot defaults to the release cap of fifteen (owner decision R2-3) and refuses
any larger value. The count includes every job that holds or is acquiring a
provider allocation (`pending`, `provisioning`, `awaiting_key_ceremony`, and
`ready`), so queued work reserves capacity before a provider call. A
`deleting`, failed-delete, `deleted`, or failed-create job frees its slot;
unconfirmed deletion spend is guarded by the budget alert and the
`stuck_deletion` report, and a failed create's leftover provider resources are
reported as `incomplete_create` (#2019). A failed create returns to `pending`
only through the admission fence: `retry` of a failed create, and the fleet
reconciler's resume of a first-attempt rejection, are refused with
`503 activation_unavailable` (`ActivationAdmissionError`) at the cap, under
`--disable-new-activations`, or behind a closed runtime gate, and write
nothing. The standalone `creek-provisioning-fleet reconcile` holds no
admission policy, so it reports such a create but never resumes it; the Fly
pilot's scheduled reconcile passes the control plane's policy. The count and new job/alias insert share one
SQLite write transaction; concurrent API processes cannot cross the cap. Start
the API with `--disable-new-activations` to refuse every new activation id with
`503 activation_unavailable`. An exact existing id remains replayable, and
status, routing, retry of a failed delete, export, and deletion do not depend
on create admission.
The refusal writes nothing and the provider-free API makes no Fly request.

The checked-in contract is
[`contracts/provisioning-v1/openapi.json`](contracts/provisioning-v1/openapi.json).
Clients submit `{activation_id, consumer_identity}`, where `consumer_identity`
is a stable opaque account subject in the bearer-authenticated requester's
namespace. The single mounted `adepthood` service bearer can therefore own one
isolated allocation per activated Adepthood user. Job ownership always comes
from the bearer, never from this body field. Clients poll `status_url`, retry
only a `failed` job whose `retryable` flag is true, and request deletion through
the same job URL.

## Worker composition

`ProvisioningWorker` claims SQLite rows under expiring leases. A process crash
leaves the row durable; after the lease expires, another process reclaims the
same job id. Provider adapters receive the full durable job so provider
resources can be reconciled by the canonical activation id even if a process
crashed before persisting its provider result. Stable failures are recorded as
`FailureReason` values, and raw exception detail is discarded before
persistence or logging.

The worker takes two injected boundaries:

- `ProviderDriver`, which creates/deletes provider resources;
- `OneTimeCredentialHandoff`, which delivers an identical result at most once
  to the authenticated consumer backend and retains no plaintext in the test
  implementation.

`FakeProviderDriver` and `FakeOneTimeHandoff` prove the contract under tests.
They are not deployment drivers. `FlyProviderDriver` is the first deployment
adapter and implements ADR-0013 Decision 3.

## Run the production worker (#1805)

`creek-provisioning-worker` is the only production composition that creates or
deletes Fly allocations. It binds `ProvisioningStore`, `FlyProviderDriver`,
`EncryptedFileFlySecretManager`, and `HttpOneTimeCredentialHandoff`; neither
test fake is reachable from the entry point. The required public routing URL is
the same stable origin handed to every allocation; readiness uses its separate
bounded Fly wait. The loop claims one leased job at a time. `SIGTERM` or
`SIGINT` interrupts an idle poll immediately, while an in-flight provider,
callback, or store boundary is allowed to reach its bounded timeout and settle
its lease before the process exits. An unclean process exit leaves the claim
durable and the next worker resumes it when the lease expires.

Create an owner-only secret-state directory and mount five owner-only regular
files. The master key is exactly 32 raw bytes. The CA certificate and private
key sign a distinct wildcard certificate for each Machine's private hostname;
the same CA certificate belongs in the routing service's trust store. The Fly
token must be a short-lived organization deploy token. The callback bearer is
rotated separately from Adepthood's control-plane bearer.

```console
install -d -m 0700 /var/lib/creek/runtime-secrets /run/creek-secrets
chmod 0400 /run/creek-secrets/fly-token \
  /run/creek-secrets/runtime-master-key \
  /run/creek-secrets/runtime-ca.crt \
  /run/creek-secrets/runtime-ca.key \
  /run/creek-secrets/adepthood-handoff-token

creek-provisioning-worker \
  --database /var/lib/creek/jobs.sqlite3 \
  --fly-token-file /run/creek-secrets/fly-token \
  --fly-organization creek-vaults \
  --fly-image registry.example/creek@sha256:<digest> \
  --fly-token-expires-at 2026-09-14T12:00:00+00:00 \
  --routing-public-url https://vault-router.example.com \
  --routing-readiness-timeout-seconds 20 \
  --secret-state-directory /var/lib/creek/runtime-secrets \
  --secret-master-key-file /run/creek-secrets/runtime-master-key \
  --tls-ca-certificate-file /run/creek-secrets/runtime-ca.crt \
  --tls-ca-private-key-file /run/creek-secrets/runtime-ca.key \
  --handoff-url https://adepthood.internal/internal/vault-provisioning/completions \
  --handoff-token-file /run/creek-secrets/adepthood-handoff-token
```

The non-secret options are `--database`, `--fly-organization`, `--fly-image`,
`--fly-token-expires-at`, `--routing-public-url`,
`--routing-readiness-timeout-seconds`, `--fly-api-base-url`, `--fly-region`,
`--fly-app-prefix`, `--fly-cpu-kind`, `--fly-cpus`, `--fly-memory-mb`,
`--fly-rootfs-size-gb`, `--fly-volume-size-gb`,
`--fly-volume-snapshot-retention-days`, `--vault-port`,
`--secret-state-directory`, `--handoff-url`, `--poll-interval-seconds`,
`--lease-seconds`, `--provider-timeout-seconds`,
`--callback-timeout-seconds`, `--oauth-authorization-server`, the diagnostic
one-shot `--max-jobs`, and the one-shot `--roll-mcp-oauth REQUESTER CONSUMER`
(see [MCP OAuth settings per activation](#mcp-oauth-settings-per-activation-1974)). The
mounted-secret path options are `--fly-token-file`,
`--secret-master-key-file`, `--tls-ca-certificate-file`,
`--tls-ca-private-key-file`, and `--handoff-token-file`; their values are file
paths, never credentials. Every mounted file and the state directory is refused
if group- or world-accessible, and symlinked mounted files are refused.

Issuance writes an AES-256-GCM bundle durably before any plaintext leaves the
secret boundary. Its filename and associated data contain only an activation
digest; the authenticated ciphertext binds the activation plus its exact
requester/consumer ownership. A retry or process restart therefore returns
byte-identical consumer registry and TLS material. Revocation writes a
content-free tombstone before deleting the ciphertext and is safe to repeat.
The Machine receives the single-consumer registry, leaf certificate, and
private key only through Fly's `files` contract; no secret enters its
environment or metadata.

The routing deployment injects `EncryptedFileRoutingCredentialVerifier` into
#1807's `build_routing_app`. The verifier mounts only the encrypted state
directory and master-key file—never the Fly token or TLS CA private key—and
returns the requester/consumer pair authenticated inside exactly one active
bundle. It compares every active credential in constant time, returns the same
anonymous miss for unknown, revoked, corrupt, or conflicting ownership, and
persists and logs none of the presented value. A restarted verifier reads the
same durable state immediately; it never issues or revokes credentials.

`creek-provisioning-router` is the production composition around that verifier.
Its read-only secret adapter loads the existing encrypted, owner-bound runtime
bundle for exact Machine verification before waking a vault. It holds no CA
signing key, never creates a missing bundle, and refuses revocation. Both the
private-TLS and Fly replay compositions use this adapter; fleet-only processes
continue to refuse runtime-secret access entirely.
The process also mounts the short-lived org deploy token used by its separate
Fly routing provider and the CA certificate used to authenticate private vault
Machines; the verifier itself still receives neither. A non-loopback bind
requires `--tls-cert` and `--tls-key`. The private `httpx` client trusts only the
mounted CA. Before each cold start the routing provider requires enough token
lifetime for every bounded Fly boundary plus the proxied request, so a process
that reaches its rotation window sheds traffic rather than attempting a route
with a token that can expire mid-flight.
A cold start asks Fly's `wait` endpoint to hold for
`--routing-readiness-timeout-seconds`; that one call reads for the readiness
budget plus a fixed 5 s margin, whatever `--provider-timeout-seconds` is, so
Fly's own timeout answers first. The router refuses to start when
`--request-timeout-seconds` is shorter than the readiness budget, since such a
request deadline could never carry a slow wake (#2197).

```console
creek-provisioning-router \
  --database /var/lib/creek/jobs.sqlite3 \
  --fly-token-file /run/creek-secrets/fly-token \
  --fly-organization creek-vaults \
  --fly-image registry.example/creek@sha256:<digest> \
  --fly-token-expires-at 2026-09-14T12:00:00+00:00 \
  --secret-state-directory /var/lib/creek/runtime-secrets \
  --secret-master-key-file /run/creek-secrets/runtime-master-key \
  --private-tls-ca-certificate-file /run/creek-secrets/runtime-ca.crt \
  --host 0.0.0.0 --port 8840 \
  --tls-cert /run/creek-secrets/router.crt \
  --tls-key /run/creek-secrets/router.key
```

The router takes the worker's Machine-size flags (`--fly-cpu-kind`,
`--fly-cpus`, `--fly-memory-mb`, `--fly-rootfs-size-gb`,
`--fly-volume-size-gb`) with the same defaults, because it routes to a
Machine only when its guest, root filesystem and volume match that size
exactly. Give the router and the worker the same values; the managed pilot
passes one argument set to both, so its halves cannot disagree (#2196).

The router's client to each vault ignores the proxy environment (#2045).
`HTTP_PROXY`, `HTTPS_PROXY`, `ALL_PROXY` and `NO_PROXY` cannot move a user's
request off Fly's private network, and the client dials the `.internal` name
or 6PN address itself. That client trusts only the CA in
`--private-tls-ca-certificate-file`, never `SSL_CERT_FILE` or `SSL_CERT_DIR`.
The Fly Machines API client still follows the proxy environment, because it
carries no user content.

The Adepthood callback is an authenticated HTTPS POST to
`/internal/vault-provisioning/completions`. A `204` includes an identical
replay; `409` and other non-timeout 4xx responses are terminal conflicts, while
transport failures, `408`, `425`, `429`, and 5xx responses are retryable. No
response body is logged or copied into an exception.

Treat the `provisioning worker ready` log after configuration validation and
process liveness as the health signal. `provisioning worker stopped
processed=<count>` confirms a graceful drain. Absence of a fresh ready signal
after restart, an exited process, or retryable jobs accumulating past one lease
duration is unhealthy. The worker admits a claim only while the mounted Fly
token has enough remaining lifetime for ten serialized provider timeout
boundaries, the callback timeout, and one lease duration. That deterministic
window covers the longest normal one-app/one-volume/one-Machine create or
delete reconciliation plus settlement headroom. The check runs before every
claim, not only at process startup. On entering the window the worker logs a
content-free rotation warning, leaves pending work unclaimed with its attempt
count unchanged, drains no new work, closes its transports, and exits.

A Fly `401` after an earlier request boundary is a retryable authentication
failure. The current claim settles as failed without hiding or deleting an app,
volume, or Machine whose prior outcome succeeded. Recovery is: stop the worker;
preserve the SQLite file, encrypted runtime-secret directory, and master key
together; correct the provider or callback dependency; mount a fresh unexpired
Fly token; update `--fly-token-expires-at`; have the owning Adepthood control
plane requeue each failed job whose `retryable` flag is true; then restart. The
reconcile-first create/delete path adopts or removes partial resources before
settling, so neither billable resources nor teardown are stranded. Never delete
encrypted bundle state to fix a retry: doing so can mint a conflicting
credential for an already-created Machine.

Rotate the Fly token by stopping the worker, replacing the owner-only file with
a new short-lived org deploy token, updating `--fly-token-expires-at`, and
restarting. A token already inside the claim-admission window is refused at
startup; a token that enters it while the worker is idle causes the process to
exit before another claim. Rotate the handoff bearer by installing the same new
file in Adepthood and Creek during a drain, then restart the worker. Rotate the
runtime master key or CA only by draining all work and re-encrypting/reissuing
every live bundle under an explicit migration procedure; replacing either file
alone makes durable retries fail closed. Back up the encrypted state directory
and SQLite database atomically; the mounted keys stay in the secret manager,
never in that backup.

### MCP OAuth settings per activation (#1974)

With `--oauth-authorization-server <issuer>` (the pilot reads the same option,
or `CREEK_PILOT_OAUTH_AUTHORIZATION_SERVER`), every activation issued from then
on stores two non-secret values in its encrypted bundle beside the pool
bundle, and its Machine environment carries them as `CREEK_MCP_RESOURCE_URL`
and `CREEK_MCP_AUTHORIZATION_SERVER` on both runtimes:

| Value | Derivation |
|---|---|
| Resource URL | The handed-off vault URL (`--routing-public-url` plus `/v1`) with `/v1` replaced by `/mcp` — the same rule Adepthood applies to the URL it is handed. |
| Issuer | `--oauth-authorization-server`, verbatim. Must be `https`. |

Neither is a secret, but both are stored encrypted, kept out of every `repr`,
and never logged. Machine verification stays exact and per activation: a
record with the values verifies only the environment carrying exactly them; a
record without them — every activation issued before #1974, whose stored
document has no `mcp_oauth` member and reads as none — verifies only the
legacy environment. Configuring the issuer therefore re-verifies no existing
Machine, and an existing vault keeps routing.

To move an existing vault across, wait for it to scale to zero (or stop it),
then run the worker's composition once with the selector:

```console
creek-provisioning-worker <the worker's usual options> \
  --oauth-authorization-server https://adepthood.example \
  --roll-mcp-oauth <requester> <consumer>
# on the pilot: creek-managed-vault-pilot --roll-mcp-oauth <requester> <consumer>
```

The roll accepts only a Machine that is exactly its legacy shape and stopped,
writes the values into the record, updates the Machine in place (still
stopped; the next route starts it), and re-verifies it. A Machine already
carrying its record's values is left alone, so the command is safe to repeat,
including after an interrupted update. It exits `0` rolled or already current,
`1` when no ready allocation is owned by that pair, `2` on drift, a record
holding other values, or no configured issuer, and `75` while the Machine is
still running — record and Machine untouched, so it keeps routing. Between the
record write and the Machine update a route to that one vault is refused;
re-run the roll to finish. A change of issuer or address for a record that
already holds values is not this transition and is refused.

### Rolling every allocation off the shared audience (#2004)

Before #2002 every allocation's record named the shared edge resource,
`<edge>/mcp`, so one agent token was valid at every vault. #2002 gives each
*new* allocation its own `<edge>/a/<slug>/mcp` behind
`--per-allocation-mcp-resource`, and #2003 routes it at the edge. Existing
allocations move through the same `--roll-mcp-oauth` selector: with
`--per-allocation-mcp-resource` set, the roll has a second transition, shared
resource to per-allocation resource.

It is recognized exactly: the record holds the configured shared edge resource
and issuer, and the Machine is exactly that record and stopped. The roll mints
the slug once, writes it into the record, then updates the Machine in place,
still stopped. A record that holds no settings yet (legacy) goes straight to
its own resource. If the roll is interrupted between the record and the
Machine, the record already names its slug and the Machine still names
`<edge>/mcp`. That one shape is also recognized, and a re-run finishes with
the same slug. Any other issuer, edge or Machine shape is drift and refused,
with record and Machine untouched.

Each roll logs one content-free line, `mcp oauth roll: <report>`:

| Report | Meaning | Exit |
|---|---|---|
| `rolled` | Record and Machine moved together; the Machine is stopped. | `0` |
| `already-current` | Already on its own resource; nothing written, even while running. | `0` |
| `refused(provider_unavailable, retryable)` | The Machine is running; untouched, it keeps routing. Retry after it scales to zero. | `75` |
| `refused(provider_rejected)` | Drift; untouched. | `2` |
| `refused(record)` | The record holds other settings, or no issuer is configured. | `2` |

Without `--per-allocation-mcp-resource` the roll behaves exactly as in #1974,
and a shared allocation reports `already-current`.

An agent holding a token or refresh family for the old `<edge>/mcp` audience
must reconnect after its vault is rolled. This is accepted before release.

The fleet check lists every live allocation whose record is not its own
resource under the configured edge: shared, legacy, or naming another edge or
issuer. Revoked records are skipped, and an unreadable record fails the check
rather than passing it. Run it with the worker's composition (the pilot takes
the same selector):

```console
creek-provisioning-worker <the worker's usual options> \
  --oauth-authorization-server https://adepthood.example \
  --check-mcp-audience
```

It logs only a count and exits `0` when none remain, `3` when any do, and `2`
when the records cannot be read or no issuer is configured. It cannot be
combined with `--roll-mcp-oauth`.

Do the cut-over in this order:

1. Confirm Geoffe-Ga/adepthood#3584 is live, so Adepthood mints each token
   for the per-allocation URL it was handed.
2. Enable `--per-allocation-mcp-resource` on the worker and the edge (the
   pilot's one switch drives both), so new allocations get their own resource
   and the edge routes `/a/<slug>/mcp`.
3. Roll every allocation with `--roll-mcp-oauth <requester> <consumer>`,
   re-running each `75` once its Machine has stopped.
4. Run `--check-mcp-audience` until it exits `0`.
5. Only then add `--refuse-shared-mcp-audience` to the edge. The edge enforces
   the order itself: with that switch it refuses to start while the fleet
   check over its encrypted records is non-empty or unreadable, naming only
   the count.

### Converging vault Machines after an upgrade (#1869)

`--converge-vault-machines` is the third one-shot selector on the worker and
the pilot, exclusive with the two above. It composes exactly like them, so
`--fly-organization` and the credential scope the run to one organization,
and `--fly-image` with the runtime settings is the policy it converges to.
It walks the store's ownership-bound allocation set (every ready,
provider-managed, undeleted allocation, in provider allocation id order) and
reads each activation record through `ReadOnlyFlySecretManager`. It never
issues, rotates or revokes a credential, and never writes a record.

```console
creek-provisioning-worker <the worker's usual options> \
  --converge-vault-machines \
  [--converge-apply] [--converge-rollback] \
  [--converge-journal <owner-only file>] [--converge-limit <n>]
# on the pilot: creek-managed-vault-pilot --converge-vault-machines ...
```

| Option | Meaning |
|---|---|
| (none) | Dry run: plan every allocation and print the document; nothing is written. |
| `--converge-apply` | Update stopped Machines. Requires `--converge-journal`. |
| `--converge-rollback` | Restore journaled priors instead (a dry run unless `--converge-apply`). Requires `--converge-journal`. |
| `--converge-limit <n>` | The most Machine updates one run makes. Default `1`. |
| `--converge-journal <file>` | This upgrade's write-ahead journal: created owner-only, refused unless owner-only, regular and integrity-checked. |

A Machine is converged only when `FlyProviderDriver.plan_vault_machine` finds
its identity exact and only policy-owned fields drifted (the rule is stated in
the [pilot runbook](managed-vault-fly-pilot.md#upgrade-existing-vault-machines-1869)).
The prior config is journaled before the update, with file values only as
digests. `converge_vault_machine` re-reads the Machine, refuses it retryably
if it changed since it was planned, updates it in place to the
provision-time request (`skip_launch`, so still stopped), and re-verifies it
with `_verify_machine`. `verify_vault_machine_ready` then runs the route's
start-and-wait readiness proof. The run carries on past a failed Machine and
reports it (#2208); re-proving a Machine an earlier run left unproven counts
against `--converge-limit` like an update. A run holds an exclusive lock on
`<journal>.lock` for its duration; a run that finds it held exits `75`.

After each allocation's Machine pass, the run also compares the volume's
snapshot settings with policy (`plan_vault_volume`) and, when applying,
updates a drifted volume and verifies Fly's answer (`converge_vault_volume`).
The drift is reported as `volume.snapshot_retention` and
`volume.auto_backup_enabled`. A volume-only change reports the allocation as
`would-converge`, then `converged`. Whenever the volume drifted, the entry also
carries a `volume` line with the volume's own outcome, so a `skipped-running`
Machine whose volume was updated reads `"outcome": "skipped-running"` beside
`"volume": "converged"` (#2321). The update changes nothing else on the
volume, needs no stopped Machine (so it also runs for a `skipped-running`
allocation), and does not count against `--converge-limit`. The journal's
`volumes` section records each such volume before and after the update: its
id, the drifted setting names and whether it converged. A rollback leaves
snapshot settings alone. See
[Volume snapshots](#volume-snapshots-and-what-outlives-a-deleted-vault-2215).

The run prints one JSON document — mode, whether it applied, whether it hit
its bound, outcome counts, and one entry per allocation with its provider
allocation id, outcome, the volume's outcome when it drifted, and for a failure
the public reason. Drifted field names are listed too. It never names an identity, image, address or secret.

| Outcome | Meaning | Exit |
|---|---|---|
| `already-current` | Already on policy (or, in a rollback, already the prior). | `0` |
| `converged` | Updated, re-verified, and proven ready. | `0` |
| `restored` | Rolled back to its exact prior config. | `0` |
| `would-converge` / `would-restore` | Dry run: an apply would update it. | `3` |
| `skipped-running` | The Machine is not stopped and is untouched. Its volume may still change; see the `volume` line. Re-run after it scales to zero. | `75` |
| `failed-retryable` | A retryable provider failure; the run carried on. Re-run. | `75` |
| `refused-identity` | Identity mismatch, or (rollback) changed since its converge; untouched. | `2` |
| `failed` | A non-retryable failure, or `journal`: its entry belongs to another Machine or upgrade, or (rollback) its converge never finished. | `2` |

When the bound stops a run with work left, `limit_reached` is `true` and the
run exits `3`. The highest-priority status wins: `2`, then `75`, then `3`.

Routing does not converge. `prepare_replay` and `prepare_route` refuse a Machine
whose identity is exact but whose policy-owned fields are behind as
`provider_unavailable`, retryably and untouched; identity drift stays
`provider_rejected`. A provisioning retry is different. Its Machine was never
handed off and the batch never sees a non-ready job, so `_ensure_machine`
converges its own stopped Machine in place under the same identity rule and
refuses a running one retryably.

### Automatic release convergence (#2208)

On the pilot, `creek_mcp.provisioning.release_converge.ReleaseConverger`
drives the same `converge_fleet` after a release, with no operator. The
scheduler runs one pass after each completed fleet report, after the report
marks health fresh; a degraded or unavailable report skips it. The converger
is the worker's driver over `ReadOnlyFlySecretManager`, composed on its first
pass, and a pass that cannot run (journal in use, unusable journal, provider
failure outside one Machine's step) is logged, never raised, so the scheduler
outlives it. `--disable-release-converge` leaves it out.

| Constant | Value | Meaning |
|---|---|---|
| `CANARY_SIZE` | `1` | Vaults the first pass converges alone. |
| `CANARY_CONFIRMATIONS` | `1` | Later passes at which the canary must be identity-exact, drift-free and ready again before any other vault is touched. |
| `RELEASE_BATCH_SIZE` | `5` | The most Machines one later pass updates. |

Each pass is one step under the journal's lock: choose and converge the
canary; finish or confirm it (an unhealthy canary holds the release); or
converge one batch, vaults not yet tried before earlier failures, carrying on
past each failure. A release settles once no outcome is left that a later
pass could finish (`would-converge`, `skipped-running`, `failed-retryable`, or
the bound reached); a settled or rolled-back release makes no provider
request.

The journal is `<database dir>/vault-converge/release-<16 hex>.json`, named by
`release_key(driver.policy_fingerprint(), control_image)`: the SHA-256 of the
whole `FlyProviderPolicy` and the control Machine's `FLY_IMAGE_REF`
(`--fly-control-image`). Its `release` section holds the canary
(`allocation_id`, `confirmations`), `settled`, `rolled_back` (set by an
applied `--converge-rollback` before its first restore) and `last_pass`
(`phase`, `at`, `canary`, `settled`, `failed`, and the run document). The key
affects liveness only: a needless new key starts a journal whose first pass
finds every vault current.

## Fly Machines driver (#1770)

Compose `FlyProviderDriver` only in the separate worker process. The API
process remains provider-free. Its `FlyCredential` must be a short-lived,
org-scoped deploy token for a dedicated Creek organization, never a personal
access token. A controller needs organization scope because it creates one app
per activation; after app creation, narrower app-scoped operations may be added
without broadening this boundary. Supply the token through an owner-only regular
file and construct it with `FlyCredential.from_file`; do not put it in an
environment value, argument, application log, exception, database, or Machine
configuration.

`FlyProviderPolicy` requires an immutable image digest. Its reference defaults
are `iad`, one shared CPU, 1 GB RAM, a 1 GB root filesystem, and a 5 GB encrypted
volume. They are ordinary configuration values and can be changed by the
deployment. The driver creates a custom private network and deliberately calls
no IP-allocation endpoint, so there is no dedicated IPv4. The resulting
Machine starts stopped, has `min_machines_running=0`, keeps proxy `autostart`
on and proxy `autostop` off (`"off"`, which Fly reads back as `false`; #2310),
and mounts the same encrypted volume at `/vault` after every stop/start cycle.
The vault process exits by itself when idle (#2204), so nothing but the vault
decides that a job is done; the reconcile backstop below stops a vault that
never exits.

The injected `FlySecretManager` owns idempotent issuance and revocation of the
single-consumer registry plus per-Machine TLS material. Its values are installed
through the Fly Machines file contract, never environment variables, and every
secret-bearing dataclass excludes its contents from `repr`. The secret manager
must return the identical bundle when a create is replayed and make repeated
revocation a no-op.

Every provider name is derived from a SHA-256 activation digest. The volume is
named `vault_<24 lowercase hex>`, which stays within Fly's 30-character
lowercase-alphanumeric/underscore contract; app, allocation, and Machine names
retain their existing digest-derived identities. Machine metadata also carries
the allocation and activation ids. Provisioning lists and adopts those
resources before creating anything, so a partial create that left an app or
volume is resumed rather than duplicated. Deletion revokes the
consumer credential first, then stops and destroys the Machine, destroys the
volume, removes the app, and verifies absence. A partial delete stays retryable
and visible to the durable queue until reconciliation proves that no Machine or
live volume remains and the app is absent.

Fly's volume inventory retains soft-deleted entries (`scheduling_destroy`,
`fork_cleanup`, `waiting_for_detach`, `pending_destroy`, and `destroying`). Like
[Fly's official client](https://github.com/superfly/fly-go/blob/main/flaps/flaps_volumes.go),
the driver excludes those entries and `destroyed` from usable volumes and live
storage counts. Teardown continues to app deletion and confirms the receipt
only after Fly reports the app absent. This confirms removal of the managed
allocation, not physical erasure of provider-retained data or backups.

### Volume snapshots and what outlives a deleted vault (#2215)

Fly takes an automatic daily snapshot of every volume. The worker creates each
vault volume with `snapshot_retention` set from policy and
`auto_backup_enabled: true`. The retention is
`FlyProviderPolicy.volume_snapshot_retention_days`, set with
`--fly-volume-snapshot-retention-days`: an integer from 1 to 60 days (Fly's
range), default **1**, the shortest Fly allows. Without it, Fly keeps each
snapshot 5 days. Snapshots stay on because a managed vault holds the only copy
of an imported document; with a 1-day retention a lost host costs at most the
last day's imports.

The driver never lists, takes, restores or deletes a snapshot: `snapshots` is a
reserved path segment in `FLY_API_ENDPOINTS` (#2212), and Fly has no snapshot
delete at all. Its one volume update, `PUT /v1/apps/{app}/volumes/{volume}`,
carries only those two settings and is sent only by the operator converge
batch (below). So the following provider-side copies outlive a deleted vault,
and nothing Creek can call removes them sooner:

- **The destroyed volume.** Fly holds a destroyed volume for 24 hours, during
  which it can be restored.
- **Its snapshots.** Each snapshot taken before the deletion remains until it
  reaches the retention set on the volume: at most 1 day under the default
  policy.
- **Snapshots taken before a retention change** keep the lifetime they were
  taken under. A new retention applies only to later snapshots, so a volume
  created before #2215 can hold 5-day snapshots for up to 5 days after it is
  converged. Turning backups off would not remove existing snapshots either.

Fly stores snapshots encrypted in object storage in one US region, whatever
the volume's region. These facts are from Fly's documentation and published
security questionnaire, read on 2026-12-10.

Routing never compares snapshot settings: `_verify_volume` checks region, size,
encryption and state only, so a volume with a stale retention is still routed.
Deletion neither waits on nor calls anything to do with snapshots.

App absence is established by the credential's complete organization inventory:
the declared total must match the returned entries, and names must be nonempty
and unique. Deleted-app lookups can time out, so deletion verification and
organization-discovered fleet reports do not query apps absent from that list.
An accepted DELETE alone is insufficient; a still-listed app or unavailable or
invalid inventory leaves deletion unconfirmed and retryable.

Authenticated request handling may call `start()` and return without scheduling
a stop. The control plane never stops a vault when a job ends: the vault's own
process drains its durable jobs, closes the vault and exits when idle (#2204,
ADR-0013 Decision 3), and with restart policy `no` Fly leaves the Machine
stopped. HTTP-request lifetime is never the shutdown signal.

Successful ordinary-Fly create work performs the authenticated one-time
credential handoff and moves directly to `ready` inside the same lease-valid
write fence. The job records `custody_mode=provider_managed` and
`attested_confidential=false`; it creates no ceremony row or wrapped artifact.
The provider transparently unlocks the attached encrypted volume after a
scale-to-zero restart. Provider backup/restore is the only MVP recovery
mechanism.

## Public managed-vault routing (#1807)

The credential handoff never exposes the Machine address. Configure
`FlyProviderPolicy.routing_public_url` with the HTTPS origin of the shared
routing service; every allocation then hands Adepthood the same
`<routing-public-url>/v1` endpoint. The policy refuses plaintext, private-IP,
`.internal`, credential-bearing, query-bearing, and fragment-bearing values,
and provisioning fails before creating provider resources when this setting is
absent.

`build_routing_app` composes the public data-plane process from four injected
boundaries: `ProvisioningStore`, `RoutingCredentialVerifier`, `RoutingProvider`,
and an `httpx.AsyncClient` whose network can resolve Fly private DNS. A routing
credential authenticates to a `RoutingPrincipal(requester_identity,
consumer_identity)`; those two verified identities are the only inputs to the
store lookup. The request cannot name a job, activation, allocation, app,
Machine, hostname, IP, volume, or provider resource. Only a
`custody_mode=provider_managed`, `ready`, undeleted allocation owned by that
exact pair can route.

For the managed Fly pilot, an admitted request derives the canonical app from
the stored activation, verifies the stored provider allocation id, and
revalidates the Machine's complete immutable policy plus encrypted-volume
custody before starting it idempotently. It uses Fly's bounded
`wait?state=started` operation, then re-discovers and revalidates the Machine
and volume (so replacement or policy drift cannot produce a stale or unowned
target). The public router re-reads ownership, then returns Fly Proxy's
empty-body `307` with a delimiter-safe app/Machine target and the exact
per-allocation replay state. It never dials or emits a `.internal` address.
Deletion or replacement races therefore either replay to the current owned
Machine or fail as a content-free refusal.
Concurrent requests for the same durable allocation generation share one
in-flight preparation. A caller cancellation does not release a second start
beside the provider operation already running; cancellation still propagates
to that caller, and the single flight is forgotten when the bounded preparation
ends. A deleted and recreated owner-consumer pair has a new generation key and
can never inherit the prior Machine target.

The pilot router mounts only the published `/v1` method/path table. It preserves
the consumer bearer, contract-version and tier-ceiling headers for the vault
runtime to enforce, applies the public timeout, and caps replay bodies at Fly's
documented 1 MiB limit. The vault's Fly-only runtime requires a single
closed-shape `Fly-Replay-Src` state plus the preserved bearer before handling
the request. The generic private-TLS forwarding router remains available for
non-Fly deployments but is not the cross-network pilot path. Routing access
logs contain the requester
service identity, route template, status, duration, and correlation id; they
never contain the per-user consumer identity, credential, internal address,
provider identifier, request/response body, or content-derived metric.

Ordinary provider-managed deployments still install and require a private TLS
leaf certificate and key. The Fly replay runtime deliberately installs neither:
Fly Proxy supplies the TLS boundary, and the target accepts plaintext only
after exact Fly app/region/private-network attestation, a closed-shape replay
state, and the original consumer bearer all succeed.

The retired version-1
[`key ceremony protocol`](contracts/provisioning-v1/key-ceremony.md) and its
language-neutral vector remain only for migrated-row and interoperability
tests. `custody_mode=wrapped_artifact_only` identifies those historical rows
without claiming that the artifact ever controlled runtime storage. It is not
a production activation mode. A future attested implementation must prove key
use at first initialization and every restart before it may expose a ceremony
or set `attested_confidential=true`.

## Fleet reconciliation, telemetry, and budget alarms (#1769)

ADR-0013 Decisions 4, 6, and 7 are operated from a third process,
`creek-provisioning-fleet`. It shares the SQLite file with the API and worker,
holds a Fly driver whose secret manager refuses to issue or revoke, and can
therefore inventory and stop Machines but never provision or delete. Nothing
here changes the `/control/v1` job contract: stuck, orphan, and budget
conditions are operator-side classifications, not job states.

```console
creek-provisioning-fleet report \
  --database ./provisioning-state/jobs.sqlite3 \
  --policy-file ./provisioning-state/fleet-policy.toml \
  --fly-token-file ./run-secrets/fly_token \
  --fly-organization creek-vaults \
  --fly-image registry.example/creek@sha256:<digest> \
  --fly-token-expires-at 2026-12-31T00:00:00+00:00 \
  --inventory-file ./provisioning-state/apps.json
```

`report` observes and exits `0` when clean, `3` when any alert is present, and
`1` when the provider inventory could not be read (it never prints a "clean"
report in that case). `reconcile` takes the same arguments and additionally
performs three bounded repairs: stopping a live allocation's Machine that has
run continuously past `max_continuous_running_seconds`, requeueing a retryable
failed delete, and requeueing one first-attempt `provider_rejected` create only
when the durable store has no allocation and provider inventory contains no
Machine or volume (an absent app or exactly one deterministic empty app).
That last repair exists for a fixed deployment recovering an app-only partial
create; any billable residue, second failure, other reason, or existing durable
allocation remains terminal and raises an `incomplete_create` alert for operator
investigation. Stopping an overrunning Machine interrupts background work, so
run `reconcile` on a schedule you accept for that, and `report` everywhere else.
Both commands print one JSON document with
the keys `observed_at`, `telemetry`, `divergences`, `alerts`, `estimate`,
`review_triggers`, and `inventory_mode`, and log each alert as
`fleet alert kind=<kind> subject=<id>` with nothing else on the line.
An incomplete create that the bounded reconciler successfully requeues is not
alerted; a refused repair or any terminal residue remains both reported and
alerted, so scheduled commands cannot call it clean.

The production fleet driver first calls Fly's documented org-scoped
`GET /v1/apps?org_slug=...`, validates the closed response shape, and keeps only
names matching the exact managed-vault prefix and activation-digest shape.
It then inspects apps derived from live/pending-deletion allocations plus those
discovered names, so a store-forgotten orphan remains visible. Confirmed-deleted
jobs are not enough to hide an app that still exists in the provider inventory.
`--inventory-file` remains an additive cross-check for the output of
`fly apps list --json`; names outside the strict prefix are never requested.

### Policy file

Every rate, budget, duration, and review threshold is operator configuration
read from `--policy-file`. The file is parsed with `parse_float=Decimal`, so
`0.15` is exactly `0.15`. The values below are reference assumptions from
ADR-0013 Decision 4, not defaults: the tool has no defaults and refuses to
start without every key. They are injected assumptions for billing tests and
operations, never as business logic.

```toml
[budget]            # reference assumptions from ADR-0013 Decision 4, not defaults
currency = "USD"
monthly_budget = 500.00
volume_gb_month_rate = 0.15
stopped_rootfs_gb_month_rate = 0.15
running_hour_rate = 0.0082
# snapshot_gb_month_rate = 0.02   omit -> the component is reported as unpriced
# egress_gb_rate = 0.02

[policy]
max_continuous_running_seconds = 86400   # one day; refused below 36000 (#2310)
stuck_deletion_seconds = 3600

[review]            # ADR-0013 Decision 7 thresholds, supplied by the operator
activated_vaults = 500
provisioned_volumes = 1000
months_over_budget = 3

[usage]             # optional, copied from the provider invoice each month
# snapshot_bytes = 0
# egress_bytes = 0
# running_seconds = 0
# pool_min_residency = 1   the pool's declared warm minimum, from the vendor's terms
```

`max_continuous_running_seconds` is the reconcile backstop: a guard against a
vault that never exits, not a pacing tool. It must exceed the longest healthy
pass at the capacity envelope, because a stop cuts whatever job is running,
costs one of that job's three resumes (#2203), and leaves the Machine stopped
until the next request reaches it (its proxy autostop is off). The policy file
is refused below `CONTINUOUS_RUNNING_FLOOR` in `creek_mcp/provisioning/budget.py`,
36000 seconds: envelope v1's whole first pass is at most 1,800 CPU-seconds
(ADR-0019 decision 1, `DEFAULT_ENVELOPE`), and the vault's pacer stretches CPU
to `cpu / 0.05` of wall time (`MANAGED_VAULT_CPU_DUTY_CYCLE`), ten hours. The
recommended value, 86400 (one day), leaves room above that for request
traffic before and after a pass. ADR-0019's measured 13,000-fragment pass took
about 1 h 51 min of wall time, so a pass at 50,000 fragments runs well past the
old 14400 example.

### Alerts

| kind | meaning | response |
|------|---------|----------|
| `duplicate_resource` | a live allocation owns more than one Machine or live volume | inspect the app; the worker's create path refuses duplicates, so this is a provider-side leftover |
| `orphan_resource` | a resource exists under an app the store does not want (no job, or the job is confirmed deleted) | confirm on the provider console, then delete it there; the tool never deletes |
| `stuck_deletion` | a deletion has been unconfirmed for at least `stuck_deletion_seconds` | `reconcile` requeues a retryable failure; a non-retryable one needs the provider console |
| `continuous_running` | a Machine has been observed running for at least `max_continuous_running_seconds` | `reconcile` stops it only when the allocation is live (this interrupts background work); an orphan or deleting Machine is reported only - stop it on the provider console; `report` only reports |
| `incomplete_create` | a provider-rejected create remains terminal with residue or after its single bounded repair opportunity | inspect the deterministic app and job; a successfully requeued empty app is not alerted |
| `runtime_secret_unreadable` | a deletion has failed and its encrypted runtime-secret record cannot be decrypted, so its pool credential cannot be revoked and no retry can finish it (#1919). Raised by the supervised pilot, which holds the secret mount; this CLI does not | restore the record from a volume snapshot and requeue the deletion; or revoke that activation's key in the vendor's console, and only then remove the record, since the deletion proceeds without one |
| `pool_min_below_one` | `[usage]` declares `pool_min_residency` below one, so the shared pool may be cold (#1931). It repeats the declaration: the vault cannot observe the vendor's residency, and silence does not prove the pool is warm | check the vendor's current residency terms, then correct the figure or treat the first reflection after an idle spell as slow |
| `monthly_budget_departure` | the month estimate is greater than or equal to `monthly_budget` (equal fires) | reconcile the invoice below and revisit the budget or the fleet |

`missing_resource` and `unconfirmed_deletion` appear under `divergences` but
raise no alert: the first is expected during a partial create and the second
is the normal window between a delete request and provider confirmation.

`pending_revocation` (#1918) appears only when the reconciler is given a
pending-revocation source: a pool credential a roll replaced that the vendor
has not yet confirmed revoked. It raises `pool_credential_orphan` once it is
`stuck_deletion_seconds` old; the response is in the
[pool runbook](pool-measurement-pin.md#a-roll-whose-revocation-did-not-confirm).

### Invoice reconciliation

Each telemetry field maps to one invoice line. `sources` in the report says
where every value came from: `store` (sampled or counted by the control
plane), `provider` (read from the provider API this pass), `injected` (copied
from the invoice into `[usage]`), or `unavailable` (`null`, never `0`).

| telemetry field | invoice line | source |
|-----------------|--------------|--------|
| `provisioned_volumes`, `volume_bytes` | persistent volume GB-months | provider |
| `stopped_rootfs_gb` | stopped root filesystem GB-months | provider |
| `running_machine_seconds_fleet` (and per allocation) | Machine compute hours | store (sampled between consecutive running observations) |
| `running_seconds_injected` | Machine compute hours | injected; reported beside the sampled figure, never instead of it |
| `snapshot_bytes` | volume snapshot storage | injected or unavailable |
| `egress_bytes` | outbound data transfer | injected or unavailable |
| `pool_min_residency` | (none; the pool's declared warm minimum) | injected or unavailable |
| `machines_without_rootfs_size` | Machines whose root filesystem size the provider did not report; when non-zero, `stopped_rootfs` is also listed under `unpriced` | provider |
| `activated_allocations`, `allocations_by_state` | number of billable allocations | store |
| `duplicate_allocation_attempts` | (none; duplicate attempts the store absorbed) | store |
| `orphan_resources`, `unconfirmed_deletions`, `oldest_unconfirmed_deletion_seconds` | resources that may still be billed | provider / store |

The estimate uses injected running seconds when present; otherwise it uses the
sampled month-to-date figure, projected to the calendar month only once at
least one day of the month has elapsed (`running_basis` says which). Storage
components are full-month rates. Unpriced or unknown inputs are listed under
`unpriced` rather than silently counted as zero; a Machine whose root
filesystem size the provider omitted adds `stopped_rootfs` to that list.

Monthly walkthrough: when the invoice for a closed month arrives, copy its
snapshot, egress, and running figures into `[usage]`, then run
`report --record-month YYYY-MM` naming that closed month. The tool refuses a
month that has not ended, computes the month's compute from its own stored
running buckets (or the injected `[usage]` running seconds) without any
projection, and writes the result to `provisioning_budget_months`; compare
`estimate.estimated_month` and its `components` with the invoice lines.
Record every month: the three-rolling-months review trigger reads only
calendar-consecutive recorded months ending at the latest one, so a gap ends
the window rather than being skipped.

### Deletion receipts

Every path that moves a job into `deleting` (a consumer delete or a migrated
expired ceremony) opens a content-free receipt in
`provisioning_deletion_receipts`.
The receipt is confirmed - with provider, provider allocation id, and the
resource classes removed (credential, machine, volume, app) - inside the same
write fence that marks the job `deleted`; a retryable failed delete bumps its
`attempts`, and only a non-retryable failure marks it `failed`. The receipt
carries the requester and consumer subjects the store already holds and never
a vault URL, credential, provider token, or ceremony material. Databases
upgraded from schema v3 receive a receipt flagged `backfilled` for any
deletion already in flight.

### Emergency fleet stop

```console
creek-provisioning-fleet emergency-stop --database ... --policy-file ... \
  --fly-token-file ... --fly-organization ... --fly-image ... --fly-token-expires-at ...
```

The emergency fleet stop calls `FlyProviderDriver.stop` for every allocation
the store still owns, which stops the Machine without detaching its volume. It
destroys no volume, Machine, or app, issues no `DELETE`, continues past a
per-allocation provider failure, prints a per-allocation outcome list, and
exits `1` if any stop failed. Stopping interrupts background work in progress;
the durable worker resumes it on the next claim.

### Review checkpoint (ADR-0013 Decision 7)

Decision 7 requires reviewing the one-app/one-Machine driver at 500 activated
vaults, 1,000 provisioned volumes, a material change in confidential-compute
availability, or three rolling months above the approved fleet budget,
whichever comes first. The report surfaces these as `review_triggers`:
`activated_vaults` and `provisioned_volumes` compare telemetry with the
`[review]` thresholds, `months_over_budget` reads the durable
`--record-month` history, and `confidential_compute_change` is raised by
passing `--confidential-compute-changed` when the operator judges that a
material change has happened. The thresholds are policy values; the ADR
numbers above are the example, not defaults.

## State and retry rules

- `pending` is claimable create work.
- a create lease moves it to `provisioning`;
- a successful ordinary-Fly provider result plus authenticated handoff moves it
  directly to `ready`, records `custody_mode=provider_managed`, and reports
  `attested_confidential=false`;
- `awaiting_key_ceremony` and `custody_mode=wrapped_artifact_only` remain
  readable only for historical rows and are not reachable through the public
  contract;
- stable failures become `failed` and are retryable only when explicitly
  recorded as safe;
- delete changes any live state to `deleting` and opens a pending deletion
  receipt; only provider confirmation moves the job to `deleted` and confirms
  the receipt.

Activation ids remain durable aliases. Repeating one returns the same job;
distinct concurrent ids for the same requester/consumer-subject pair resolve to
its one live job, so two API processes cannot create two billable allocations.
Each requester/subject pair may retain at most 256 activation aliases. Existing
aliases remain idempotent after the limit is reached; an additional distinct
alias is rejected with `409`.
