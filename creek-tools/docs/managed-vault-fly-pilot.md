# Managed-vault Fly pilot

This is the production checklist for the first provider-managed Creek pilot.
It supplements the component reference in
[provisioning-control-plane.md](provisioning-control-plane.md). It is not an
authorization to spend money. Stop before the first provider mutation until
the owner records explicit cost authorization, the exact organization, region,
public domains, alert destination, cleanup window, and maximum permitted spend.

The pilot is intentionally bounded to fifteen live allocations and a USD 60.00
monthly alert (owner release decision R2-3: cap 15 vaults, alert at USD
60/month). Fly does not supply a hard billing limit or native billing alert,
so the Creek admission fence is the resource cap and the scheduled fleet report
plus the operator's monitoring destination is the alert. A free allowance is
not a cap.

A job uses an admission slot while it holds, or is acquiring, a provider
allocation: `pending`, `provisioning`, `awaiting_key_ceremony`, and `ready`.
A `failed` create frees its slot (#2019). If it left provider resources
behind (a post-provision handoff failure leaves its app, Machine, and volume
running), every fleet report flags them as `incomplete_create`, and
`continuous_running` still stops an overrunning Machine. Its return to
`pending`, by requester `retry` or by the reconciler's resume of a
first-attempt rejection, is re-admitted through the same fence as a new
activation: the cap, `--disable-new-activations`, and the R2-4 alert gate all
apply, and a refusal writes nothing. A job that is releasing its vault
(`deleting`, a `failed` delete, or `deleted`) frees its slot. Spend from a
deletion the provider has not yet confirmed, or from a failed create's
leftovers, is guarded by the USD 60.00 alert and the fleet report, not by the
cap.

## 1. Freeze and authorize the coordinates

1. Record the exact Creek `origin/main` SHA and require exact-main CI plus an
   independent LGTM. Build only that clean commit. Record the Adepthood main SHA
   separately.
2. Record the approved maximum spend, pilot duration, region, two TLS names,
   alert recipient, and cleanup owner. Do not infer any of them from an existing
   account.
3. Create or select a dedicated Fly organization that contains only the pilot
   control app, image-carrier app, and managed-vault apps. A personal
   organization is not a dedicated Fly organization.
4. Bootstrap a named, org-scoped deploy token with an expiry of no more than
   90 days (owner decision R2-2, #1868). Record its ID and expiry in the pilot
   config (`--token-id` and `--token-expires-at` when rendering, which become
   `CREEK_PILOT_FLY_TOKEN_ID` and `CREEK_PILOT_FLY_TOKEN_EXPIRES_AT`); the
   scheduled report alerts 72 hours before expiry
   (`provider_credential_expiring`, #1867). The service and every pilot
   automation use that scoped token, never a personal token; personal tokens
   remain forbidden. Store it in an owner-only mounted file; never put it in a
   checked-in file, command argument, log, evidence bundle, or long-lived
   environment value. Record only its non-secret token ID and expiry so the
   owner can rotate or revoke it with `fly tokens revoke <token-id>`. The
   7-day bridge token rotated on 2026-10-27 predates this policy: replace it
   with a 90-day token at its next rotation, recording the new ID and expiry.
   This is the controller runtime token in
   [section 8](#8-access-to-the-vault-organisation), which sets the rules every
   token follows.
5. Use the read-only evidence token (section 8) for evidence collection when a
   mutation is not required. Revoke every standing token when the pilot window
   closes (section 7).

Fly's current token commands and scope definitions are documented in
[Access tokens](https://fly.io/docs/security/tokens/). A typical owner-driven
bootstrap is `fly tokens create org --name <name> --expiry 2160h`; the token is
written directly to a mode-0400 file rather than copied into a transcript.
Every provider process (worker, router, fleet report, deploy helper) refuses a
recorded expiry more than 90 days away, so a longer-lived token cannot be
recorded by mistake.

The expiry warning is computed from the recorded value only; Creek never
calls Fly's token API to discover it and never reads the token for it. The
default 72-hour window is configurable with `--fly-token-warning-hours` (or
`CREEK_PILOT_FLY_TOKEN_WARNING_HOURS`). The report re-raises the alert on every
scheduled pass until the recorded expiry changes. An expiry that has already
passed raises the same kind with "expired" wording and then refuses the pass,
as does a missing expiry, which is a configuration gap and never treated as
fine. The alert's private wording names only the token ID and expiry; the
delivered payload carries only the kind's count.

## 2. Publish immutable images

Build the root `Dockerfile` for vault Machines and
`Dockerfile.control-plane` for the single control Machine from the frozen main
SHA. Push both to a private registry in the dedicated organization and resolve
each registry manifest to a full
`registry.fly.io/<carrier>@sha256:<64-hex>` immutable digest. Never pass a tag
to `--fly-image` or the deploy helper. The worker, replay router validation
policy, fleet command, live Machine inspection, and restore drill must all name
the vault digest; the deployed control Machine must report the separate control
digest.

Fly documents private image publication and cross-app reuse within one
organization in
[Managing Docker images](https://fly.io/docs/blueprints/using-the-fly-docker-registry/).
After publication, compare the manifest digest with each Machine's returned
`image_ref.digest`; a matching tag is not evidence.

## 3. Deploy one supervised control Machine

The provisioning API, worker, router, and scheduled fleet command share one
durable SQLite/storage boundary and one failure domain. Deploy
`creek-managed-vault-pilot` as exactly one Fly Machine with exactly one volume;
do not place the boundaries in independent process groups or attach copies of
the volume. The process supervises its public edge, durable worker, and fleet
schedule: an early component exit makes `/__fly/health` return an empty `503`,
stops its peers, and lets the reviewed Fly restart policy replace the process.
Health remains unavailable until the edge and worker are ready and the first
provider-authoritative fleet report has completed. A stale schedule also
returns `503`; report exit `3` is the expected alert-delivery result and
remains healthy, while exit `1` (provider unavailable) is retried as the #2195
amendment below describes.
`SIGTERM` closes admission to new work, lets the current bounded claim settle,
stops all components, then releases provider transports. Mount
`jobs.sqlite3` and the encrypted runtime-secret directory below `/data` so one
atomic volume snapshot captures both. Keys and bearer credentials remain
separate Fly secret-backed files and are not part of that snapshot.

**Amended by #1866 (2026-10-31): a provider credential refusal degrades
instead of exiting.** Owner decision R2-4 of 2026-10-27 ("when the alert
channel fails: keep routing, retry alerts, refuse new activations") sets a
degrade-don't-exit posture for the pilot, and #1866 extends it to a `401` or
`403` from the Fly Machines API. Before this, a revoked org token made every
report exit `1`, the scheduler stopped its peers, and Fly's three-restart cap
left the control Machine stopped, so Adepthood met a ten-second connect
timeout and nobody was alerted (incident 2026-10-13). Now the report exits `4`
and the supervised process stays up with `provider_auth_failed` set:
`/__fly/health` returns `503`; the control plane refuses every new activation
with the existing `503 activation_unavailable`; the worker claims nothing, so
no create and no deletion runs against an unverified provider (a deletion
request is still accepted and runs once the provider is verified); and the
edge keeps answering `/v1/*` with the existing fast
`503 temporarily_unavailable`, because the router's per-request provider call
is refused the same way. Entering the state delivers one
`provider_credential_rejected` alert, retained and retried by the R2-4 alert
relay if the sink is down; it carries only the kind's count, never token
material, provider identifiers, or URLs. The first later report that succeeds
clears the state, reopens admission and claims, and restores health. The
state is held in memory, and `fly secrets set` restarts the Machine, so
mounting a new token starts the process clear; a token still refused is
caught again by the first report, which runs at boot while health is still
`503`. Adepthood's alert receiver validates a closed kind
list: deploy this build only after it admits `provider_credential_rejected`,
or the alert is refused and stays owed, keeping admission closed until it is.

**Amended by #2195 (2026-12-02): a transient provider failure is retried, not
fatal.** Until this change every other provider failure (exit `1`: a timeout,
`429` or `5xx` from the Fly Machines API) still raised out of the scheduler,
so one blip in the five-minute report stopped the edge and the worker and,
after Fly's three restarts, left every vault unreachable. Now such a pass is
logged (`fleet pass found the provider unavailable consecutive=N`), counted,
and the scheduler waits for its next interval; no repair runs on that pass, and
a reconcile that met it stays due and runs after the next completed report.
Entering an episode delivers one `provider_unavailable` alert through the same
R2-4 relay. Admission and worker claims are not closed by it. After two
unavailable passes in a row (`MAX_CONSECUTIVE_UNAVAILABLE_PASSES`) the report
counts as stale and `/__fly/health` returns `503`, while the edge and the
worker keep serving; the first completed report restores health. Every fleet
call is bounded by `--provider-timeout-seconds`, the flag the router uses.
Misconfiguration (an invalid policy file, an expired or unrecorded token
expiry) still fails the scheduler exactly as described above. As with
`provider_credential_rejected`, deploy this build only after Adepthood's alert
receiver admits `provider_unavailable`.

**Amended by #2207 (2026-12-03): a slow fleet pass is reported, not fatal, and
its window scales with the fleet.** A pass inventories every vault serially
(an app read, a Machines read and a volumes read per vault, after one
organization listing: 301 Fly calls at 100 vaults), and until this change a
reconcile that took longer than the 120-second window raised, which stopped
the edge and the worker as an exit `1` does. Now both the report and the
reconcile are timed against a window of `FLEET_PASS_BASE_SECONDS` (30 s) plus
`FLEET_PASS_SECONDS_PER_ALLOCATION` (3 s) per active allocation
(`creek_mcp/provisioning/fleet_pass_timing.py`). The reconcile keeps
`CREEK_PILOT_RECONCILE_WINDOW_SECONDS` as its floor, so at the release cap of
15 vaults (75 s) the reviewed 120 s still governs. A pass that overruns is
logged (`fleet <report|reconcile> overran its window elapsed=… window=…
consecutive=N`), counted, and the scheduler carries on at its next interval.
Entering a run of overruns delivers one `fleet_pass_overran` alert through the
same R2-4 relay; after two in a row (`MAX_CONSECUTIVE_OVERRUN_PASSES`)
`/__fly/health` returns `503` while the edge and the worker keep serving, and
the first pass back inside its window restores it. As with
`provider_unavailable`, deploy this build only after Adepthood's alert
receiver admits `fleet_pass_overran`. The same change makes routing
authentication decrypt one bundle per request rather than every bundle: the
router holds, in memory only, a keyed HMAC of each bundle's credential under a
key derived from the secret master key, and decrypts and verifies in full
only the bundle that digest selects. Nothing derived from a token is written
to disk or logged.

- The one `*.fly.dev` endpoint dispatches `/control/v1/*` to the control API
  and `/v1/*` to the replay router. It preserves the original bearer for the
  selected authentication realm and never tries either token against the
  other. It accepts application traffic only with exactly one expected `Host`,
  one `X-Forwarded-Proto: https`, and one `Fly-Forwarded-Port: 443`, then strips
  all forwarding and replay headers before dispatch. `/__fly/health` is the
  sole content-free exception for Fly service checks.
- Fly Proxy terminates public TLS for this dedicated listener and forwards
  plaintext over Fly's private WireGuard mesh. This narrow Fly-only entry point
  is allowed to bind `0.0.0.0:8080`; the generic API and router executables
  continue to reject non-loopback plaintext. Do not install a leaf TLS key in
  the control Machine.
- Build the control image from `Dockerfile.control-plane`. Its root bootstrap
  validates that `/data` is the exact mounted volume, narrows ownership and
  modes only for `/data`, `/data/runtime-secrets`, and the seven declared
  secret-backed files, plus the organization pool admin key when — and only
  when — the Machine declares `CREEK_POOL_ADMIN_KEY_IN_USE = "1"`
  ([ADR-0016](architecture/ADR/0016-shared-confidential-warm-inference-pool.md)
  Decision 3.4; see [the pool runbook](pool-measurement-pin.md) section 4). It
  then irreversibly drops groups, gid, and uid to `10001`
  before importing the long-running runtime. Secret values in environment
  variables, symlinked files, empty files, extra links, and oversized files
  are startup failures; the admin key's environment form is refused in both
  regimes. After the mounts, startup verifies the pool admin key's custody and
  refuses with its own content-free code when a key declared in use is
  malformed, undated or expired. It refuses the same way when the Machine
  declares no key in use but carries an expiry for one, or a file at the key's
  path: an environment edit that drops the flag cannot turn custody off
  (#1946).
- A replay vault Machine explicitly starts as root only through
  `creek_mcp.provisioning.fly_vault_bootstrap`. That bootstrap validates the
  exact `/vault` mount and the two exact injected consumer/replay files,
  normalizes only those paths, then irreversibly drops groups, gid, and uid to
  `10001` before importing the plaintext-behind-Fly-Proxy vault runtime.
  The image-user override and bootstrap `exec` command share exactly one
  `config.processes` entry; Fly ignores `config.user`, and process overrides do
  not inherit `config.init.exec`. Both the process list and command are verified
  before accepting a vault. On a fresh ext4 mount, bootstrap removes `lost+found`
  only when it is the sole entry and an empty, non-symlink directory. Recovered
  data and existing vault contents are never removed or overwritten.
- Managed vaults are local-only for the operator, with two exceptions
  (amended by [ADR-0016](architecture/ADR/0016-shared-confidential-warm-inference-pool.md)).

  The first is for the **writer**
  ([ADR-0015](architecture/ADR/0015-request-scoped-byok-on-managed-vaults.md),
  amended 2026-10-16). A request that carries the writer's own Anthropic or
  OpenAI key in `X-Creek-Provider` and `X-Creek-Provider-Key` is answered by
  that vendor for OPEN and PERSONAL content, for that request only; INTIMATE
  is still forced local or refused, and the key is never stored or logged.

  The second is the **shared confidential warm-inference pool**. A managed
  vault ships no inference runtime and a 1 GB Machine cannot hold a model, so
  OPEN and PERSONAL inference without a writer's key routes to one pool
  instead of to a local runtime that does not exist. The vault's half of that
  contract (#1894) is a `pool` provider behind
  `creek/classify/llm/pool_boundary.py` and exactly one destination beyond
  loopback, `CREEK_POOL_URL`, read from the Machine environment and settable
  from no vault config. The pool is not cloud — no operator key is involved
  and no consent variable is read — and it is not intimate-eligible either:
  INTIMATE never leaves the vault process under either implementation, forced
  local or refused at the one `ModelRouter` chokepoint before any dial. The
  pool is pinned to the same `00-Creek-Meta`-external manifest the local model
  uses, by `model_name` and `runtime_inventory_digest`, and a pool reporting
  any other identity is refused before a prompt is sent. `creek-container-health
  --check pool` reports that identity, and makes no generation, because a
  canary on the pool would be a billed vendor call. There are no retries and
  no second destination: pool down, identity mismatch or an admission refusal
  is a refusal, never a substituted model. What the operator pins, how a
  re-pin is reviewed, which ADR-0016 Decision 3.3 conditions are still open
  owner escalations, and the warm-minimum evidence T19 asks for are in
  [pool-measurement-pin.md](pool-measurement-pin.md). The vendor is not
  chosen and no spend is authorized, so nothing there may be run against a
  vendor yet.

  Everything below governs the operator's key and is unchanged. The
  provisioner sets `CREEK_MANAGED_VAULT=1`
  on every vault Machine, on both the replay bootstrap and the default image
  entry point, and rejects a Machine whose marker has drifted. A managed vault
  refuses to start, with "startup refused" and exit `2`, while
  `CREEK_CLOUD_CONSENT` or the legacy `CREEK_ANTHROPIC_CONSENT` is set to
  consent. The replay runtime refuses it even without the marker. Never set
  either consent variable on a managed vault Machine. While a managed vault
  serves, cloud consent stays off even if a variable appears after boot.
  Self-connected vaults keep their opt-in.
- With `CREEK_PILOT_OAUTH_AUTHORIZATION_SERVER` set, the provisioner also
  writes `CREEK_MCP_RESOURCE_URL=https://<pilot>.fly.dev/mcp` and
  `CREEK_MCP_AUTHORIZATION_SERVER` into every vault Machine it provisions
  (#1974), stored per activation in its encrypted bundle and verified exactly.
  The resource URL is shared by every pilot vault, so each vault pins the
  token's `sub` to its own consumer identity. A vault provisioned before that
  keeps its legacy environment, and keeps routing, until rolled with
  `creek-managed-vault-pilot --roll-mcp-oauth <requester> <consumer>` while
  its Machine is stopped
  ([provisioning-control-plane.md](provisioning-control-plane.md#mcp-oauth-settings-per-activation-1974)).
- Preserve the hard live-allocation cap (release value fifteen; the pilot
  parser refuses zero, negative, and above-release values) and Fly replay's inclusive
  1 MiB body ceiling. The pilot journal lifecycle is supported; larger
  `/v1/uploads` requests are unavailable during the pilot and receive Creek's
  existing published `422` before any replay header is emitted.
- Schedule provider-authoritative `report` passes in the same process without
  writing raw report bodies or alert subjects to platform logs. An alert pass
  posts only the closed alert-kind counts to the configured authenticated
  HTTPS sink; only `204` after at most three bounded attempts is delivery.
  Exit `0` is clean and exit `3` means the report raised alerts; both refresh
  health. Exit `1` or a report older than two scheduled intervals makes the
  Machine unhealthy. An alert-delivery failure does not: under owner decision
  R2-4 ("when the alert channel fails: keep routing, retry alerts, refuse new
  activations") the pilot keeps routing every existing vault, retries the
  undelivered alerts, and refuses new activations until an alert is delivered
  again; see [section 4](#4-configure-reporting-and-alert-delivery). The
  reviewed Fly config also enables
  serialized `reconcile` passes every 3,600 seconds with a 120-second accepted
  interruption window. Report and reconcile never overlap. Since #2207 an
  over-window pass is alerted and counted rather than fatal, and two in a row
  make health fail closed; see the #2207 amendment above. Omitting both
  schedule values disables
  repair; configuring only one or a window at least as long as its cadence is
  a startup refusal.

Render `deploy/fly-pilot/fly.toml.template` only through
`creek-fly-pilot-deploy render`. The renderer rejects mutable images,
placeholder drift, and delimiter-bearing coordinates and pins `app`, one
`[[http_service.checks]]`, one volume mount, `force_https`, restart policy, and
one `[[files]]` entry per base64 Fly app secret. It also pins a rolling deploy
with one unavailable Machine, `SIGTERM`, a 300-second Fly kill timeout, and
`on-failure` with three retries. `--pool-admin-key-expires-at` is **optional**
and omitting it is the default: the rendered config then declares
`CREEK_POOL_ADMIN_KEY_IN_USE = "0"`, carries no `CREEK_POOL_ADMIN_KEY_B64`
entry, and requires no admin-key secret — which is the regime a pilot rendered
today is in, since no vendor is chosen and no admin key exists. Passing a
timezone-aware instant switches the config into the in-use regime: it appends
the `CREEK_POOL_ADMIN_KEY_B64` `[[files]]` entry, so that Fly app secret must
then be set out of band like the other seven, and it makes every admin-key
custody refusal binding. Both `render` and `deploy` print the regime as
`Fly pilot pool admin key custody: in-use` or `not-in-use`. The operator
must first create
the named app and volume and set each declared base64 secret out of band. The
live `deploy` mode requires the SHA-256 of a private, short-lived authorization
record bound to the exact app, organization slug and private provider
organization ID, region, the exact USD 60.00 pilot spend cap
(`max_spend_usd_cents = 6000`),
`cross_network_replays_enabled=true`, and the admin-key regime as
`pool_admin_key_in_use`, `true` or `false`. A deploy whose
`--pool-admin-key-expires-at` does not match that answer is refused before any
Fly call, so forgetting the flag cannot drop the key's custody (#1946). The
record's `schema` is `creek_fly_pilot_deploy_authorization_v2`; a v1 record,
which has no such answer, is refused. Pass the approved mode-0400 or mode-0600
org-token file with `--token-file`; the helper requires the effective operator
to own the regular file, admits Fly's exact `FlyV1 ` prefix separator and
provider token alphabet, rejects symlinks and every other whitespace,
multiline, control-bearing, delimiter-bearing, or oversized value, strips all
ambient credentials and Fly configuration from the child process, and creates a
disposable mode-0700 `HOME` with a sole mode-0600 flyctl config. The helper
writes the complete validated token as flyctl's unquoted `access_token` scalar;
flyctl's official parser removes the authorization scheme itself. A fresh
`last_login` value marks only the start of that disposable command session so
current flyctl does not misclassify the file-backed scoped token as an expired
interactive login; the token's provider-enforced caveats and expiry remain
authoritative. The owner-only source file remains unchanged. The token is never
placed in argv or an environment value, and the home is removed on every exit.
Runtime credentials remain owner-only mounted files. Before
mutation the helper verifies the exact organization slug/ID and the target
app's membership with read-only flyctl calls. It also inventories Machines and volumes: only an
empty pair or one already exact, admissible Machine/volume pair may proceed.
Duplicate, partial, drifted, or uninspectable state is refused before mutation.
It then runs
`fly deploy --ha=false`; the supervised command runs with the release default
`--maximum-live-allocations 15` and
fails unless provider output reports exactly one started Machine and one
encrypted attached volume in the approved region, with the exact control image
digest, guest shape, restart policy, `/data` mount, and public service. It
never prints provider identifiers or response bodies.

Each vault remains on its own custom private network. Before the authorized
pilot window, the owner explicitly runs
`fly orgs cross-network-replays enable --org <dedicated-org> --yes` and records
that private fact; the deploy helper never changes this organization-wide
setting. Public routing returns Fly's documented empty-body `307` with a
closed-shape `Fly-Replay` app/Machine/state target only after exact Machine and
encrypted-volume verification. The vault accepts plaintext only in its
Fly-specific runtime, and only when a single closed-shape `Fly-Replay-Src`
state matches its mounted per-allocation secret **and** the original bearer is
valid. Source metadata fields are semicolon-separated, as emitted by Fly Proxy.
Direct, spoofed, duplicate, conflicting, comma-separated, or mixed-delimiter
headers are `401`. The ordinary single-vault Docker runtime keeps its private TLS
certificate and key requirement unchanged.

Restart the combined process with `--disable-new-activations` to close admission. An exact
existing activation ID remains replayable, while every new activation ID gets
`503 activation_unavailable`. The refusal is committed under the same SQLite
write fence as the live count, makes no provider request, and creates no alias,
job, app, Machine, root filesystem, volume, or credential. Status, routing,
export, retry, and deletion for existing allocations remain available.

### Upgrade existing vault Machines (#1869)

A vault Machine records the vault image and runtime config of the control
plane that created it. Publishing a new vault image (section 2) or shipping a
release that changes the runtime config leaves every existing vault behind
policy. Routing verifies each Machine exactly and never changes one, so after
the control Machine is redeployed with a new `CREEK_PILOT_VAULT_IMAGE` (or a
runtime-config change), an older vault answers with the fast
`503 temporarily_unavailable` until it is converged. The refusal is retryable,
and Adepthood degrades the reflection meanwhile. A Machine whose identity
differs is still a permanent rejection: routing never trusts a Machine whose
app, volume or secrets do not match its allocation.

Since #2208 the control plane converges the fleet **on its own** after a
release (owner decisions of 2026-12-22, replacing R2-1's operator-run batch).
The operator watches it and steps in only for a failure. The safety rule is
the same for the automatic pass and the operator command:

- **Exact identity.** Convergence needs the exact name and region, the
  `creek_allocation_id`/`creek_activation_id` metadata, the root filesystem,
  and one encrypted `/vault` mount on the allocation's own volume. The image
  must be an immutable digest. Every secret file must be one the
  allocation's own record reproduces at that path. Anything else is
  `refused-identity` and is never written.
- **Policy-owned fields only.** Only `image`, the runtime `env`,
  `processes`, `init` and `user`, `guest`, `services`, `restart` and `files`
  may differ. The update writes exactly what a new provision would write.
- **Stopped Machines only.** A running vault is `skipped-running`, untouched:
  a job in progress is never interrupted. It keeps the old image until the
  vault's own idle exit stops it (see [Machine lifetime](#machine-lifetime-2204)),
  and a later pass converges it.
- **No volume or credential change**, except the volume's snapshot settings.
  The volume is never detached, replaced or recreated. A volume whose
  snapshot retention or automatic backup differs from policy is updated to
  it even while its Machine is `skipped-running`, as described in
  [Snapshot retention](#snapshot-retention-2215). Both
  paths read activation records through the read-only reader the router
  uses, so neither can issue, rotate or revoke the consumer credential.

#### Automatic release convergence (#2208)

The control Machine's scheduler runs one release-converge pass after every
completed fleet report (every `--fleet-interval-seconds`, 300 by default). A
report the provider refused or could not answer skips the pass. Each pass
holds an exclusive lock on the release's journal and does one step:

1. **Canary.** The first pass converges one vault alone
   (`CANARY_SIZE = 1`): it records the prior config, updates the stopped
   Machine, re-verifies it exactly and proves readiness the way a route does
   (start, bounded wait, re-verify). The Machine is left running, and the
   vault's own idle exit stops it about five minutes later, once nothing
   keeps it up.
2. **Confirm the canary.** On a later pass the canary must be healthy again
   (`CANARY_CONFIRMATIONS = 1`): still identity-exact, no drift, and started
   within the routing readiness timeout. Until it is, no other vault is
   touched and each pass logs
   `release converge: canary <allocation> is not healthy (...); the rest of the fleet waits`.
   A canary whose own update failed is retried alone.
3. **The rest in small batches.** Each later pass converges at most
   `RELEASE_BATCH_SIZE = 5` Machines. A pass carries on past a Machine that
   fails, and logs it as
   `release converge: vault <allocation> <outcome> reason=<reason>`. A vault
   that failed is retried only after every vault not yet tried. At 100
   vaults a release takes about 20 passes (about 100 minutes at the default
   interval); a vault answers `503` until its own turn.
4. **Settled.** Once nothing is left that a later pass could finish (no vault
   behind policy, running or failed retryably), the release is settled and
   later passes make no provider request. A release that settled with
   failures logs
   `release converge: settled with <n> failed vault(s); see <journal>`.

Every pass logs one line,
`release converge: phase=<phase> canary=<allocation> counts={...} journal=<path>`,
naming allocation ids, outcomes and field names only. Read them with
`fly logs --app <control-app>`.

Each release has its own owner-only journal in `/data/vault-converge/`,
`release-<16 hex digits>.json`. A release is the driver's whole vault policy
(including `CREEK_PILOT_VAULT_IMAGE`) plus the control Machine's own image
(Fly's `FLY_IMAGE_REF`, or `--fly-control-image`), so redeploying either
starts a new journal. Besides each Machine's prior config (secret file values
as SHA-256 digests only), the journal's `release` section holds the canary,
whether the release settled, and the last pass: its phase, time, outcome
counts and a `failed` list of
`{provider_allocation_id, outcome, reason, drift}` entries.

To stop automatic convergence during an incident, redeploy the control
Machine with `--disable-release-converge`. Convergence then waits for the
operator command below.

#### When a vault fails to converge

Read the newest journal's `release.last_pass.failed` from the control
Machine, after discovering the app in the dedicated organization and
confirming the control app belongs to it:

```console
fly apps list --org adepthood-managed-vault-pilot
fly ssh console --app <control-app> --command \
  "sh -c 'ls -t /data/vault-converge/release-*.json | head -1'"
```

- `failed-retryable` is retried by later passes on its own.
- `refused-identity` is never converged automatically: investigate the
  Machine's identity before anything else.
- `failed` (a non-retryable provider answer, or `journal`: the entry belongs
  to another Machine or upgrade) needs the operator command below once the
  cause is fixed.
- A canary that stays unhealthy holds the whole release. If the new image is
  bad, roll back (step 4 below).

#### Operator command

`creek-managed-vault-pilot --converge-vault-machines` is the same converge
run by hand, over `fly ssh console`. Name the release's journal from
`/data/vault-converge/` with `--converge-journal`: the command and the
automatic pass then share one record. A run that finds the journal in use by
a pass exits `75`; run it again.

```console
fly ssh console --app <control-app> --command \
  "creek-managed-vault-pilot --converge-vault-machines"
```

1. **Dry run (the default).** The command mutates nothing. It prints one
   JSON document listing each allocation as `would-converge` with the
   drifted field names (`image`, `env.<NAME>`, `processes` and so on),
   `already-current`, `skipped-running` or `refused-identity`. A `volume`
   line beside the outcome says the volume's snapshot settings would change
   (or, when applying, did): they change even while the Machine is
   `skipped-running`. Stop and investigate any `refused-identity` before
   applying.
2. **Apply in batches.** Add `--converge-apply`, the release's journal, and
   a bound. The default bound is one Machine:

   ```console
   creek-managed-vault-pilot --converge-vault-machines --converge-apply \
     --converge-journal /data/vault-converge/release-<digits>.json \
     --converge-limit 1
   ```

   The run carries on past a Machine whose update or verification fails and
   reports it (#2208); the bound, not a halt, limits how many a bad image
   can reach. Re-proving a Machine an earlier run updated but did not prove
   ready counts against the bound. Re-run until it exits `0`.
3. **Verify.** A converged vault reports `converged`; a later run reports it
   `already-current`. Confirm one real reflection routes, and that the
   scheduled fleet report stays clean.
4. **Roll back if the new image is bad.** Run the same command with
   `--converge-rollback` and the release's journal (a dry run that lists
   `would-restore`), then add `--converge-apply`. Rollback restores only a
   Machine that is still exactly what this journal's converge left, and only
   while it is stopped. It rebuilds the secret files from the record, which
   must match the recorded digests, then verifies the restored config
   exactly. An applied rollback marks the journal rolled back, and the
   automatic pass never touches that release again (it logs
   `release converge: held, the release was rolled back`). A restored vault
   is behind the current policy, so finish by redeploying the control
   Machine with the prior `CREEK_PILOT_VAULT_IMAGE`; until then those vaults
   answer `503`.

Re-running after any interruption is safe. A Machine already converged is
`already-current`; one updated but not yet proven ready is re-verified, not
re-updated. The journal is never overwritten with a later prior, and one
journal belongs to one upgrade. Exit statuses are `0` done, `3` work remains
(a dry run found some, or the bound was reached), `75` retry later (a running
Machine, a retryable provider failure, or a journal in use) and `2` refused
(identity, an unusable journal, or a non-retryable failure). The full outcome
table is in
[provisioning-control-plane.md](provisioning-control-plane.md#converging-vault-machines-after-an-upgrade-1869).

### Deploy from GitHub Actions

`.github/workflows/deploy-managed-vault-pilot.yml` replaces the hand-run image
upgrade. It runs `deploy/fly-pilot/deploy-pilot.sh`, which issues the same
commands the operator ran by hand. It only ever uses `fly machine update`.
Never run `fly deploy` against the controller app: that replaces the
controller Machine from a stale saved release config and has caused an outage.

The workflow rolls images only. A release that changes the runtime config a
vault Machine is created with (env, guest, services, files) is converged by
the control plane's [automatic release convergence](#automatic-release-convergence-2208)
once the controller runs the new release.

#### One-time setup

1. **Environment.** In the repository's Settings → Environments, create
   `managed-vault-pilot`. Add the operator as a required reviewer, enable
   "Prevent self-review" if a second reviewer exists, and restrict deployment
   branches to `main` (or to protected branches). Until a reviewer approves,
   the job does not start and the secret is not released.
2. **Token.** Create a dedicated org-scoped token. Do not reuse the
   controller's runtime token, so this one can be revoked on its own:

   ```console
   fly tokens create org --org adepthood-managed-vault-pilot \
     --name github-actions-pilot-deploy --expiry 2160h
   ```

   A per-app deploy token (`fly tokens create deploy -a <app>`) is not
   enough. One run touches the image-carrier app, the controller app and
   every `creek-vault-*` app. It is the GitHub Actions deploy token in
   [section 8](#8-access-to-the-vault-organisation), and that section's token
   rules apply. Record the token ID and expiry beside the controller's, and
   rotate it before it expires.
3. **Secret.** Store the whole printed token, including the `FlyV1 ` prefix,
   as the environment secret `FLY_API_TOKEN` on `managed-vault-pilot`. Do not
   store it as a repository secret. It is the workflow's only secret.

#### Run

Open Actions → **Deploy Managed-Vault Pilot** → *Run workflow*, and leave
"Use workflow from" on `main`. A dispatch from any other branch fails in its
`main-only` job before approval is requested, and a `ref` whose commit is not
on `main` is refused before anything is built.

| Input | Default | Meaning |
|-------|---------|---------|
| `ref` | `main` | Commit to deploy. It must already be on `main`, and its latest `CI/CD Pipeline` run on that exact SHA must have concluded `success`, or the run refuses. |
| `deploy_vault` | `true` | Build `Dockerfile` as `vault-<sha8>`, roll each vault Machine (`--skip-start`), then repin the controller's `CREEK_PILOT_VAULT_IMAGE`. |
| `deploy_controller_image` | `false` | **Opt-in.** Build `Dockerfile.control-plane` as `control-<sha8>`, take an on-demand snapshot of the controller's `/data` volume, then set the controller's image and `CREEK_PILOT_CONTROL_IMAGE`. A controller built from main has not been rolled out yet. |
| `dry_run` | `true` | Build, push, smoke and snapshot, then print every mutating command without running it. |

Start with a dry run. Read the printed plan, then dispatch again with
`dry_run` off. Each run does the following:

- Pushes each image and deploys it only by its `@sha256:` digest.
- Smokes each image's `creek_mcp.contract.CONTRACT_VERSION` against the
  source tree.
- Snapshots every Machine before and after the deploy, and fails if any
  config field moved other than the intended `image` and pin.
- Checks that every vault image equals the controller's pin, because a
  mismatch is a policy `503`.
- Checks that `/__fly/health` returns `204`.

The concurrency group queues a second dispatch behind a running one and never
cancels a deploy that is in progress.

The repository is public, so job logs, the summary and the artifact are
readable by anyone. The snapshots replace every Machine file `raw_value`
(vault Machines carry per-allocation secrets inline) with its SHA-256 before
anything is written. When a `fly machine update` fails, its output is masked
the same way before it is printed. The snapshots still name app and Machine
IDs.

#### Roll back

The job summary lists the old and new digests and the exact rollback
commands. These are the same `fly machine update` calls with the old
digests: each vault Machine first, then the controller repin. Run them from a
laptop with an org token minted for this rollback alone, named for it, and
revoked the same day ([section 8](#tokens)). The redacted before/after snapshots are uploaded as
the `managed-vault-pilot-snapshots` artifact for 30 days. If an opt-in
controller roll migrated the state store, restore `/data` from the volume
snapshot the run took first (`fly volumes snapshots list <vol-id> -a <app>`).
Re-dispatching an older `ref` is not a rollback: it rebuilds the image under a
new digest.

### Machine lifetime (#2204)

A vault Machine runs one main process, `creek-fly-vault`. That process decides
when it is done and exits by itself.

**What keeps a vault up.** Any one of these:

- a request in flight on the public listener, including a long-lived `/mcp`
  stream and a synchronous write still on its thread;
- a durable job running or queued, or an MCP `draft` or `author` composition
  running;
- the start-up resume (#2203) not yet finished re-queuing what an earlier
  process left;
- less than five minutes (`IDLE_EXIT_SECONDS`, 300 s) since the latest of
  process start, the last request, and the last job ending.

A job keeps the vault up for as long as it runs, with no request arriving at
all. Nobody has to poll it.

**What stops it.** When none of those holds at a check (every 15 s), the
process logs one content-free line, `idle exit after <n>s`, shuts the public
listener down gracefully, stops the private alerts listener and exits 0. With
restart policy `no`, Fly leaves the Machine `stopped`. The next replayed
request starts it again: the router starts a stopped Machine itself, and the
proxy's `autostart` does too. Pulls of owed alerts on the private listener
are not activity, so a vault that is only being pulled for alerts still
stops.

**The proxy never stops a vault (#2310).** Vault Machines are created and
converged with `autostart: true` and `autostop: "off"` (the Machines API reads
`"off"` back as `false`). Only the process decides that it is done, so a job
with no traffic is never cut off by the proxy. Routing accepts only that
service: a Machine still carrying the earlier `autostop: "stop"` (read back
as `true`) is behind policy, answers the retryable
`Fly Machine awaits release convergence` refusal and is rewritten by the
converge ([Upgrade existing vault Machines](#upgrade-existing-vault-machines-1869)) like any other stale field. Every Machine created before #2310
is in that state until converged.

**The reconcile backstop.** `reconcile` stops a live Machine observed running
for `max_continuous_running_seconds`, which cuts any job in flight, spends one
of its three resumes (#2203) and, with autostop off, leaves the Machine
stopped until the next request reaches it. It guards against a vault that
never exits; it is not a pacing tool, so it must exceed the longest healthy
pass at the envelope. Set it in the operator policy file to:

```toml
[policy]
max_continuous_running_seconds = 86400
```

The policy loader refuses any value below 36000 seconds
(`CONTINUOUS_RUNNING_FLOOR`): envelope v1's whole first pass is at most 1,800
CPU-seconds, ten hours of wall time at the vault's 5% duty cycle (ADR-0019).
The earlier example of 14400 (four hours) would now be refused; a pass at
50,000 fragments runs longer than that.

**After a deploy that changes this setting**, check one vault by hand:

1. Deploy the control plane and the vault image, then converge every vault
   (automatically, or with the [operator command](#operator-command)).
2. On one converged vault, start a pass and send it no traffic. Confirm with
   `fly machine status <machine-id> --app <vault-app>` that it stays
   `started` until the job ends and reaches `stopped` a few minutes after
   (the idle exit's five minutes plus one 15 s check).
3. Confirm the operator policy file's `max_continuous_running_seconds` is at
   least 36000; 86400 is recommended. The loader refuses a smaller value, so
   a control plane that starts has passed this check.

## 4. Configure reporting and alert delivery

The pilot policy file uses `currency = "USD"` and
`monthly_budget = 60.00` (R2-3). Fill every current Fly rate from the dated pricing
source or the actual invoice; do not copy stale example rates. Missing snapshot,
egress, or root-filesystem inputs remain unknown and unpriced in the report and
are never entered as zero merely to obtain a clean estimate.

Each scheduled report captures provider inventory and fails visibly for:

- `duplicate_resource`;
- `orphan_resource`;
- `stuck_deletion`;
- `continuous_running`;
- `incomplete_create` when a failed create still owns provider resources, or
  a provider rejection remains terminal after bounded reconciliation;
- `monthly_budget_departure`;
- `provider_credential_expiring` when the recorded Fly token expiry is within
  the warning window (72 hours by default), has passed, or was never recorded
  (#1867);
- unknown and unpriced cost inputs.

The shared pool's spend is a separate line, in euros, kept on each vault rather
than in this report. Each vault meters the tokens it sends and names
`monthly_budget_departure` in its own log at €5, half the pilot key's €10
monthly cap (R4-1, R4-2). `python -m creek_mcp.container_health --check pool` prints the
month to date. Prices must be pinned first; see
[Spend metering and the €5 alert](pool-measurement-pin.md#spend-metering-and-the-5-alert-r4-2-2007).

**Deploy order for a new alert kind: receiver first.** Adepthood's alert
receiver validates its own closed kind list (adepthood#3646), so it knows a
kind only once a release of its own has added it. It refuses a payload naming
any kind it does not know with `400`, which Creek treats as an alert-delivery failure
under R2-4 below. That failure repeats on every retry, so it keeps new
activations refused, and holds back every other owed count, until the receiver
admits the kind. A new kind therefore ships to Adepthood's receiver first, then
to Creek: deploy a Creek build that can raise it only after the receiver admits
it. `provider_credential_expiring` followed this order, and so did
`pool_min_below_one` (#1931) and `runtime_secret_unreadable` (#1919), which the
receiver has admitted since adepthood#4093.

Configure `/internal/vault-provisioning/alerts` on the approved Adepthood HTTPS
origin with the existing mounted handoff bearer. The supervised process sends
exactly `{"schema":"creek_fleet_alert_v1","counts":{...}}`; every key is one
closed alert kind and every value is a positive aggregate count. It never
sends an alert subject, allocation/job/provider identifier, URL, or response
body. The sink must return `204`; transport failures and transient statuses are
retried within the fixed three-attempt, five-second-per-attempt budget.

When that budget is exhausted, the pilot follows owner decision R2-4: *keep
routing, retry alerts, refuse new activations* (#1999). The failure no longer
stops the supervisor and no longer makes the Machine unhealthy:

- The edge, worker, and scheduler keep running, so existing vaults keep
  routing and their status, retry, and delete requests keep working. The pass
  still counts as a completed provider report for health freshness.
- The undelivered alert-kind counts are retained and re-sent, folded together
  with any newer alerts, at most once per scheduled pass. Retries back off:
  the next attempt waits one fleet interval after the first failure, two after
  the second, then four after every later failure (5, 10, then 20 minutes at
  the default 300-second interval). Each attempt keeps the three-attempt
  budget above.
- While any alert is undelivered, `POST /control/v1/activations` refuses every
  new activation with the existing `503 activation_unavailable` response, the
  same one as `--disable-new-activations` or a full cap. The first successful
  delivery reopens admission.
- The gap is recorded through a second channel that does not depend on the
  sink. Each failed delivery adds one to the `alert_delivery_failed` counter in
  the SQLite `provisioning_counters` table and writes one content-free `ERROR`
  log line, `fleet alert delivery failed; new activations refused`, which
  carries only the consecutive-failure count, the number of pending alerts,
  and the retry delay. The open gap's start time, failure count, and owed
  alert-kind counts sit in `provisioning_alert_delivery_gaps` and
  `provisioning_pending_alerts`. Recovery closes the gap row and logs
  `fleet alert delivery recovered; new activations admitted`. A restarted
  pilot reloads an open gap, keeps admission closed, and re-sends the owed
  alerts on its first pass.

Watch the Machine log stream for that `ERROR` line: it is the only signal an
alert-channel outage produces while the Machine stays healthy. Two provider-
unavailable passes in a row (exit `1`, #2195) and stale reports still make the
Machine unhealthy.
Exercise alert delivery before admitting a user: temporarily set a test budget
below the observed non-zero estimate, confirm `monthly_budget_departure` exits
3 and reaches the recipient, then restore USD 60.00 and confirm the next scheduled
report. The transcript records the alert kind, delivery timestamp, and
acknowledgement only—not provider IDs, tokens, URLs, or response bodies. Run the
standalone report only in the approved private evidence environment when its
full subject/inventory detail is required.

### Vault-side alerts (#2049)

Some alerts are raised inside a managed vault rather than by the fleet report:
the attesting pool's five outcome alerts and the vault's local spend alert.
The vault writes each one to an owed-alert outbox on its own volume. It does
not send it anywhere. After every scheduled report pass, the control Machine
reads the outbox of each vault that the same pass observed running. It hands
the new counts to the same relay and the same
`/internal/vault-provisioning/alerts` delivery described above, then
acknowledges them to the vault. The design is recorded in the
[ADR-0013 #2049 amendment](architecture/ADR/0013-demand-provisioned-vault-lifecycle.md#amended-by-2049-2026-11-01).

**Who receives them.** The same person who receives the fleet alerts: the
alert recipient recorded in step 1, through Adepthood's fleet-alert receiver
and its operator email. The payload is still only
`{"schema":"creek_fleet_alert_v1","counts":{...}}`, so the email names the
kind and the count. It never names the vault, the user, a vendor id or an
amount. To find which vault raised an alert, use the control Machine's log
line `vault alert kind=<kind> count=<n>` for the time of the pass. In the
approved private evidence environment, `creek-provisioning-fleet report` also
lists `vault_alerts_owed`.

**What each alert asks you to do.**

| Kind | What happened in the vault | What to do |
|------|----------------------------|------------|
| `pool_attestation_failed` | The pool sidecar's attestation report did not match the Machine's pinned measurement, so nothing was sent and the pool answer was refused. | Treat it as a possible vendor measurement change. Do not widen the pin. Follow the [re-pin procedure](pool-measurement-pin.md#re-pin-procedure) only after the new measurement is reviewed. If the vendor has not announced a change, escalate to the owner. |
| `pool_credential_rejected` | The vendor answered 401/403 to this vault's pool key. | Check the organization admin key alerts first. Then roll that activation's pool bundle ([key custody and rotation](pool-measurement-pin.md#4-key-custody-and-rotation)) and confirm that the superseded key's revocation clears. |
| `pool_admission_refused` | The vault's own pool limiter refused a call. | Usually transient load. If it appears on several passes in a row, look for a runaway job on that vault before raising any limit. |
| `pool_vendor_rate_limited` | The vendor answered 429 with a rate limit, not a spent quota. | Usually transient. If it persists, check the vendor's status and the recorded rate limits, and decide with the owner whether the pool can carry the load. |
| `pool_quota_exhausted` | The vendor answered 429 `insufficient_quota`: this vault's key has spent its monthly cap (EUR 10, R4-1), and the vault's pool calls fail until the cap resets. | Decide with the owner whether to raise this key's cap or wait for the monthly reset. Tell the user if their pool features are unavailable. |
| `monthly_budget_departure` (from a vault) | The vault's metered pool spend reached the EUR 5 alert line of its EUR 10 key cap (R4-2, #2007). It is raised once per vault per month. | Review that vault's pool usage against expectations before it reaches the cap. Note that the fleet report raises the same kind for the fleet's USD 60 budget, on every pass while that holds. The log line tells the two apart. |

**Delivery guarantees, and their one bound.**

- Each alert is delivered once. The control plane records how much it has
  handed on, per vault and per outbox, before it acknowledges the vault, so a
  lost acknowledgement does not cause a second email. The one exception is a
  control-plane crash in the instant between delivery and that record: the
  alert is then delivered twice, never lost.
- A vault keeps an alert on its volume until the control plane acknowledges
  it, across restarts. The pass never wakes a stopped vault. A vault that
  autostops before any pass sees it running delivers its alerts at the first
  pass that does, every five minutes at the default interval.
- An unreachable vault is logged as `vault alerts not collected
  outcome=unreachable`. It keeps its last-known owed counts in
  `vault_alerts_owed`.
- An alert that a vault still owes does **not** refuse new activations.
  R2-4 applies to the delivery channel itself: if the receiver cannot be
  reached, vault alerts are retained, and admission closes exactly as it does
  for fleet alerts.

**Network path.** Each vault serves the outbox on a second listener, port
`8824`, bound to its `FLY_PRIVATE_IP` (6PN) only. That port is not in the
Machine's Fly service config, and the edge never routes it. The control
Machine dials `http://<vault-app>.internal:8824`. That only resolves inside the
`adepthood-managed-vault-pilot` organization, which is one more reason the
control app and the vault apps must share that organization. Requests carry
the allocation's replay state and consumer bearer, exactly as a replayed
request does. Until a vault runs an image with this listener, its reads log
`outcome=unreachable` and change nothing else, so the control Machine and the
vault image can be deployed in either order.

**Exercise it before admitting a user.** Use a disposable synthetic
allocation, never a real beta account. Stop the receiver, raise a vault alert,
and confirm three things: the `fleet alert delivery failed` line appears, the
alert stays pending, and the vault was acknowledged. Then restore the receiver
and confirm that exactly one delivery arrives. The automated version of this
drill is `tests/test_vault_alert_pull.py`.

The supervised schedule runs reconcile less frequently than report because it
may stop a Machine and interrupt background work. The reviewed config pins a
3,600-second cadence and a 120-second accepted interruption window, which the
fleet-scaled window of #2207 can only widen; the single scheduler thread makes
overlap impossible, and a pass that returns late is alerted
(`fleet_pass_overran`) and fails health after two in a row. Record the observed duration and prove that retryable stuck deletion is
requeued while non-retryable and orphan resources remain report-only.

## 5. Reviewed bounded fault drills

These drills run only after the owner approves a private drill record naming
the exact frozen revisions, one allocation, a start/end window of at most one
hour, the operator and observer, the scoped network rule or drill proxy, and
the rollback owner. Production executables accept no fault-injection flag and
do not read the drill record. The fault mechanism is an external, temporary,
destination-scoped network rule or an isolated drill proxy created for the
window and removed immediately afterward. It must not be reused as a normal
production dependency.

Never revoke a token to create a fault, alter an organization-wide provider
policy, delete a provider resource, replace a credential, or weaken TLS. Before
each drill capture provider-authoritative allocation-scoped cardinality. Keep
the configured admission cap but admit no other activation during the drill. If
the scoped control affects another allocation, changes resource cardinality,
survives its approved window, or cannot be removed immediately, abort the drill,
disable new admissions, remove the fault, and run a clean inventory report.

### Create after provider create, before handoff

1. Pre-create a temporary rule that blocks only the pilot worker's egress to
   the exact callback TLS name. Verify provider and router egress remain healthy.
2. Submit one new activation and run one worker process with `--max-jobs 1`.
   Observe privately that the provider-authoritative app, Machine, and volume
   exist while the durable job has not completed handoff. Terminate only that
   worker process during its bounded callback wait; do not stop or edit the
   created Machine.
3. Remove the callback rule before the job lease expires. Verify the durable
   retryable job, unchanged one-of-each provider cardinality, then restart the
   reviewed worker revision. It must converge the same activation through
   idempotent provider create and handoff with zero unexpected billable
   resources. Delete through the public control contract and confirm absence.

### Provider outage

1. Apply a temporary rule or isolated proxy response that blocks only the pilot
   worker's requests to `api.machines.dev`; callback and routing traffic remain
   reachable. Do not change or revoke the org-scoped token.
2. Submit one activation and run the worker once. Require a durable retryable
   `provider_unavailable` result and provider-authoritative zero allocation
   resources. Any resource appearance fails the drill.
3. Remove the rule, verify provider inventory is readable, and retry the same
   activation. It must converge once without unexpected billable resources;
   then delete it and confirm a clean report.

### Callback outage

1. Apply a temporary rule that blocks only the worker's egress to the exact
   Adepthood callback TLS name. Provider API and public router probes stay green.
2. Submit one activation and let the worker's configured callback timeout
   expire. Require a durable retryable `handoff_failed` result and exactly one
   allocation-scoped app, Machine, volume, credential, and job.
3. Remove the rule and retry the same activation. The existing provider
   resources must be reused, handoff must converge, and no unexpected billable
   resource may appear. Finish with public deletion and clean inventory.

### Readiness timeout

1. Route only one pilot router process's Fly API traffic through an isolated
   drill proxy that passes every request except the selected Machine's bounded
   provider wait request, which it holds past the configured readiness timeout.
   The private proxy configuration may contain the Machine ID; sanitized
   evidence contains only its artifact hash.
2. Request a route for the existing stopped pilot allocation. Require the
   router to refuse the request without proxying a body or issuing a second
   create. Provider-authoritative cardinality and the Machine identity stay
   unchanged.
3. Remove the proxy and restore the reviewed direct Fly API base URL. The next
   request must start and route the same Machine. A different Machine, a leaked
   response body, or an unbounded wait fails the drill.

### Routing failure

1. Apply a temporary inbound rule that blocks only public edge traffic to the
   reviewed router deployment. Do not alter the public DNS name, TLS material,
   vault Machine, provider token, or control plane.
2. From Adepthood, require the bounded request to return the documented generic
   unavailable path; it must not report ready, expose a private address, or
   create another provider resource.
3. Remove the rule, confirm the same endpoint and certificate serve the
   authenticated health probe, then route the same allocation successfully.
   Public deletion must still converge afterward.

Each private drill record is one of the exact `fault_drills` inputs consumed by
`creek-provisioning-pilot-evidence`. The reducer accepts only passed,
reversible, non-destructive outcomes with zero unexpected billable resources;
it performs no drill and contacts no network.

## 6. Backup, restore, and stop drills

### Snapshot retention (#2215)

Every vault volume carries a snapshot retention from policy: 1 day by default
(`--fly-volume-snapshot-retention-days`, 1 to 60), with Fly's daily automatic
snapshots left on. New volumes are created with it. Existing volumes take it
from the [converge batch](#upgrade-existing-vault-machines-1869), which reports
a drifted volume as `volume.snapshot_retention` or `volume.auto_backup_enabled`
and updates it. After deploying a release that changes the retention, the
automatic release convergence updates every existing volume as it reaches
each allocation.

Fly has no snapshot delete. After a vault is deleted, Fly keeps the destroyed
volume restorable for 24 hours, and each snapshot taken before the deletion
until it reaches the volume's retention. A snapshot taken before a retention
change keeps the lifetime it was taken under, so a volume that had Fly's
5-day default keeps those snapshots for up to 5 days after it converges.
Snapshots are stored encrypted in object storage in one US region, whatever
the volume's region. The full statement, with its source, is in
[provisioning-control-plane.md](provisioning-control-plane.md#volume-snapshots-and-what-outlives-a-deleted-vault-2215).

### Atomic SQLite/runtime-state snapshot

Quiesce the API, worker, and router, wait for the current bounded worker claim
to settle, then take one atomic snapshot of the storage containing both
`jobs.sqlite3` and the encrypted runtime-secret directory. The master key, Fly
token, callback bearer, public TLS key, and CA private key stay in the secret
manager and out of the snapshot. Restart the original services, restore the
snapshot to an isolated path, and start isolated API/worker/router processes
against it with network mutation disabled. Verify schema, job/allocation counts,
encrypted credential membership, deletion receipts, and idempotent restart.
That is the SQLite restore exercise; a byte copy of a live database is not.

### Stopped vault-volume snapshot

Stop the pilot vault Machine without destroying it, create an on-demand volume
snapshot, wait until the snapshot is `created`, and restore it to a new
equal-or-larger test volume in the same region. Fly documents the sequence in
[Manage volume snapshots](https://fly.io/docs/volumes/snapshots/) and
[Create and manage volumes](https://fly.io/docs/volumes/volume-manage/).
Attach the restored volume only to a temporary Machine pinned to the reviewed
immutable digest, verify a pre-authorized content-free sentinel through the
authenticated API. End the drill by destroying the temporary Machine and the
restored volume, after separate destructive cleanup authorization, and
confirming both are gone from the app's inventory. Never destroy the original
volume as part of the restore proof. The on-demand snapshot cannot be deleted:
it ages out on the original volume's retention (1 day by default). Record the
drill content-free: the date, the outcome and digests of the private
evidence, never a volume, snapshot, Machine or app id.

Run `creek-provisioning-fleet emergency-stop` against the live pilot. It stops
each owned Machine, continues past a single failure, and destroys no volume,
Machine, app, or credential. Prove existing routing restarts one allocation and
that deletion still converges afterward. The emergency stop is not the teardown
procedure.

## 7. Reconcile one invoice and close the pilot

From the dedicated organization's billing page, take one provider invoice or
current usage sample. Copy only the dated aggregate snapshot bytes, egress
bytes, and running seconds into the private policy input. Run `report` (or
`report --record-month YYYY-MM` for a closed month) and perform invoice
reconciliation line by line against volume storage, stopped root filesystem,
compute, snapshots, and egress. Record the estimate, provider aggregate, delta,
rate date/source, and every unpriced component. Never manufacture a zero.

Before closure, disable admission, delete the test account through the public
control contract, wait for its content-free receipt to confirm credential,
Machine, volume, and app absence, and run a clean fleet report. Revoking the
standing tokens in [section 8](#tokens) is the last provider mutation after
inventory is clean. Disable cross-network replays for the dedicated
organization before that revocation; do not leave an organization-wide bridge
enabled after teardown.

## 8. Access to the vault organisation

Owner decision (2026-11-30, epic
[adepthood#3885](https://github.com/Geoffe-Ga/adepthood/issues/3885)): no
standing shell or database access to a vault, break-glass only with a recorded
reason, least-privilege roles, reviewed quarterly (#2214). This section says
what that means on Fly. Most of it is procedure the operator must follow, not a
lock the platform or this repository enforces, and it says which is which.

### What Fly allows and cannot prevent

As read on 2026-12-10 from Fly's documentation and its published security
questionnaire. Re-read them at each quarterly review, because none of this is
pinned by a test in this repository.

- **SSH cannot be turned off.** Fly states that "SSH cannot be disabled per
  app, and a deploy token is sufficient to open a shell on the app's Machines."
  SSH is provided by the platform inside every Machine. The vault image has
  no sshd of its own to remove: the root `Dockerfile` installs no OpenSSH and
  gives the `creek` user the shell `/usr/sbin/nologin`.
- **Two roles, no narrower one.** An organisation has Member and Admin. Any
  member can manage Machines, volumes and secrets and reach the
  organisation's private network. There is no per-app or per-member
  restriction.
- **Little to audit.** Fly states that "There is no organization activity
  audit log and no SSH session log beyond the record of issued SSH
  certificates." That record is read with `fly ssh log`. Tokens are listed
  with `fly tokens list` (names, creators, expiry, revocation).
- **Tokens cannot be narrowed to "no shell".** The token types are `org`,
  `deploy` (one app), `readonly`, `ssh`, `machine-exec` and `wireguard`.
  Creating apps, volumes and Machines needs an `org` token, so the control
  plane cannot run on anything narrower. Caveats (`fly tokens attenuate`)
  have no documented set meaning "may create and update Machines, may not
  open a shell", and a token that can update a Machine can change the image
  or command it runs with its volume mounted. Expiry, inventory and where a
  token lives bound it; narrowing does not.
- **Sign-in.** An organisation can require SSO through Google or GitHub,
  which is how a hardware key is enforced. Fly's own two-factor setting is per
  user and cannot be required by an organisation.

What this repository does make true:

- The control plane's provider driver can make only the 14 allowlisted Fly
  Machines API calls in `FLY_API_ENDPOINTS`
  (`creek_mcp/provisioning/fly.py`), none of them exec, SSH or snapshots, and
  refuses any other (#2212). That bounds the software, not the token it holds:
  anyone holding the same token can do anything the token allows.
- The software's own way into a vault is the operator grant (#2213,
  `creek_mcp/operator_grants.py`): read-only, at most 24 hours, a reason from
  a closed set, and every call written to the vault's access log under the
  grant. It does not remove a shell's ability to read the volume.
- The only `fly ssh` this runbook uses is release convergence, on the control
  app, never on a vault Machine (see below). The control app holds the
  controller's org token and the encrypted per-vault secret bundles, so a
  shell there is as sensitive as a shell on a vault.

So the controls below are procedural and detective. They make an unrecorded
shell visible at the next review. They do not make it impossible.

### Membership

- The operator must keep no human member in the organisation day to day.
- The operator must hold exactly one break-glass identity, owned by the
  owner and used for nothing else. It is the organisation's only member and
  its admin, and it is used only to mint and revoke the tokens below, run
  the quarterly review, run the drill, and break glass.
- The operator must require SSO for the organisation, through a Google or
  GitHub identity that itself requires a hardware security key.

To check it, sign in as the break-glass identity and list the organisation's
members (the organisation's team page in the Fly dashboard, or
`fly orgs show adepthood-managed-vault-pilot`). Expect exactly one member, an
admin, and confirm SSO is required in the organisation's settings. Record the
count, never the name.

### Tokens

Every token follows four rules. The operator must:

1. **Name it for its purpose.** The name says what it is for, never who holds
   it.
2. **Give it an expiry of no more than 90 days** (R2-2, section 1). Provider
   processes refuse a recorded expiry beyond that, and the scheduled report
   warns before it lapses (`provider_credential_expiring`). A token used
   outside Creek's processes gets neither check, so the operator must hold it
   to the same ceiling.
3. **Mint it for one purpose.** No token is shared between two uses, so each
   can be revoked without stopping another.
4. **Revoke it when that purpose ends** with `fly tokens revoke <token-id>`,
   and check the next `fly tokens list` shows it revoked.

There are three standing tokens. Their IDs, names and expiries are recorded in
the private evidence store and the pilot config, never in this repository.

| Purpose | Fly type | Where it lives | Used for |
|---------|----------|----------------|----------|
| Controller runtime | `org` | An owner-only mounted file in the control Machine; the pilot entry points default to `/run/secrets/creek_fly_token` | The provider driver's 14 allowlisted Machines API calls (section 1, #2212) |
| GitHub Actions deploy | `org` | The environment secret `FLY_API_TOKEN` on `managed-vault-pilot`, released only after a required reviewer approves the run ([one-time setup](#one-time-setup)) | Rolling vault and controller images by digest |
| Evidence | `readonly` | An owner-only file on the operator's own machine, outside any checkout | Reading inventory, Machine config and billing for evidence when nothing must change (section 1) |

The required reviewer on `managed-vault-pilot` is a repository setting the
operator must keep in place; the workflow cannot enforce it.

Any other token is temporary. A [rollback](#roll-back) from a laptop uses an
`org` token minted for that rollback, named for it, and revoked the same day.
A break-glass session uses one minted for that session and revoked when it
ends.

### Break glass

Use this for a shell on a vault Machine, and for any volume or snapshot
operation against a vault that the control plane does not perform itself.
Snapshot retention is not one of them: the control plane sets it from policy
and converges existing volumes, as described in
[Snapshot retention](#snapshot-retention-2215).

1. **Prefer an operator grant.** If reading the vault through the software
   answers the need, use a grant (#2213). It is read-only, expires within 24
   hours, and every call it makes is in the vault's own access log with its
   reason (`owner_requested_support`, `security_incident` or
   `owner_data_recovery`). Stop here.
2. **Record the reason first.** Before opening a shell or touching a volume,
   add a `break_glass` entry for platform `fly` to the access record
   (below): the UTC time and a reason from its closed vocabulary. Never the
   app, the Machine, the vault's owner or what you expect to find.
3. **Do the work** as the break-glass identity, with a token minted for this
   session alone. Do only what the recorded reason covers.
4. **Close it.** Revoke the session's token. Export `fly ssh log` for the
   organisation to the private evidence store, and add its `sha256:` digest
   to the entry.
5. **Tell the vault's owner.** A grant reaches the owner through the vault's
   access log, where each row carries `operator_reason`. A shell or volume
   operation writes nothing there, so the operator must tell the owner
   directly.

The path must stay usable: a lapsed SSO hardware key or a revoked identity is
found by the drill below, not during an incident.

### Release convergence

Since #2208 the control plane
[converges a release on its own](#automatic-release-convergence-2208), with
no shell. Only the operator command — reading a journal, re-running a failed
vault, or a rollback — runs `creek-managed-vault-pilot
--converge-vault-machines` over `fly ssh console` on the control app, and each
such run is a recorded operator action. The operator must add an entry before
it with the reason `release_convergence`, and after it add the digest of that
day's `fly ssh log` export, as for steps 2 and 4 above. It needs no separate
token minted for it, but it is still a shell on the app that holds the org
token.

### Quarterly review

Every quarter, as the break-glass identity, the operator must:

1. List the members and confirm the [membership](#membership) rule holds.
2. List the tokens with `fly tokens list`. Confirm each standing token is
   named for its purpose and expires within 90 days, and that every temporary
   token is revoked.
3. Export `fly ssh log` for the organisation to the private evidence store.
4. Compare every issued SSH certificate with a recorded reason (a
   `break_glass`, `drill`, or `release_convergence` entry at that time). A
   certificate with no recorded reason is treated as a privacy incident under
   adepthood's
   [`docs/ops/privacy-incident-response.md`](https://github.com/Geoffe-Ga/adepthood/blob/main/docs/ops/privacy-incident-response.md).
5. Re-read Fly's documentation for the facts at the top of this section, and
   update it if any has changed.
6. Add an `access_review` entry for platform `fly` with the date, the member,
   admin and token counts, and the export's digest.

Scope each `fly` command to the organisation explicitly, as the repository's
CLAUDE.md requires, and confirm the flag with `fly <command> --help`.

### Break-glass drill

The operator must drill the break-glass path once before launch and once a
year after. Sign in as the break-glass identity through SSO with the hardware
key, record a `drill` entry first, mint a token for the drill, open a shell on
the pilot's own test vault (never a user's), close it, revoke the token,
export `fly ssh log`, and confirm the drill's certificate appears in it. Record
only the date, the outcome and the export's digest. A drill that fails is
fixed before launch, or within the quarter after it.

### The access record

Reviews, break-glass sessions, convergence runs and drills are recorded in the
content-free access record shared with adepthood, `docs/ops/access-record.json`
in [adepthood](https://github.com/Geoffe-Ga/adepthood), which
[adepthood#3888](https://github.com/Geoffe-Ga/adepthood/issues/3888) creates.
This runbook does not start a second one. Until that issue merges, the file's
shape and its reason vocabulary are the ones proposed there. See
[section 9](#9-evidence-boundary) for what an entry may contain.

## 9. Evidence boundary

Keep raw provider output and billing documents in the approved private evidence
store, not Git. Publish only a sanitized checklist with exact source SHAs,
immutable image digests, UTC timestamps, test counts, alert kinds, aggregate
costs, exit statuses, and hashes of private artifacts. Production credentials,
production user identifiers, vault URLs, provider resource identifiers, corpus
content, request/response bodies, TLS keys, and secret filenames never enter a
checked-in file, issue comment, CI log, screenshot, or captured evidence.

Access reviews, break-glass sessions, release-convergence runs and drills
(section 8) go in the shared access record in adepthood, never in this
repository. The same rule holds there: the raw `fly ssh log` and
`fly tokens list` output, member names, token IDs, app names and Machine IDs
stay in the private evidence store. An entry carries only dates, counts, a
reason from the record's closed vocabulary, and `sha256:` digests of the
private exports.

The final record must show: exact-main CI and deployment verification green;
independent LGTM; cap and disable tests; one activation/restart/route/delete
lifecycle; a clean scheduled report; exercised alert delivery; the scheduled
reconcile interruption window; emergency-stop recovery; SQLite restore; volume
snapshot restore; invoice reconciliation; and final resource/token cleanup.

Prepare that public record with
`creek-provisioning-pilot-evidence reduce --input <private-observations.json>`.
The input is a closed private shape and the command is offline. It validates
mandatory pass facts, derives allocation-scoped cardinalities from unique
private identifiers, hashes the exact private artifacts with SHA-256, and emits
only the versioned `managed_vault_pilot_prerequisite` block. Inspect the public
schema without private input with `creek-provisioning-pilot-evidence schema`.
Never check in the input, its paths, or the raw provider/fleet/emergency output.
