# Adepthood ↔ Creek MCP Contract

<!-- capability-set: contract-versions -->
- **Status**: Draft — pending agreement
- **Date**: 2026-06-30 (surface truthed-up 2026-08-21, #875/#1094)
- **Contract version**: `0.69.0`
- **Ontology version**: `aptitude-wavelength/2026-05-23` (see [Ontology version](#ontology-version))
<!-- /capability-set -->
- **Driving issues**: [#748](https://github.com/Geoffe-Ga/Creek-Vault/issues/748) (epic), [#749](https://github.com/Geoffe-Ga/Creek-Vault/issues/749) (this doc), [#875](https://github.com/Geoffe-Ga/Creek-Vault/issues/875) (truth-up), [#1094](https://github.com/Geoffe-Ga/Creek-Vault/issues/1094) (cross-repo reconciliation)
- **Mirrors**: [`geoffe-ga/adepthood#950`](https://github.com/geoffe-ga/adepthood/issues/950) (Adepthood's required side)
- **Boundary**: [`geoffe-ga/adepthood#927`](https://github.com/geoffe-ga/adepthood/issues/927)

> **The two version strings above are machine-checked.** They sit inside an
> invisible `capability-set` fence and
> `creek-tools/tests/test_mcp_contract_adr_shipped_surface.py` asserts they
> equal `creek_mcp.contract.CONTRACT_VERSION` and
> `creek_mcp.contract.ONTOLOGY_VERSION` at every run. The header used to read
> `0.4.0 (draft)` while the change log's own top row said `0.9.0`; that was a
> **stale header, not five unrecorded contract events**. `creek_mcp/contract.py`
> has always been the runtime source of truth, and each minor between `0.1.0`
> and `0.69.0` is now recorded in the [change log](#change-log) with the change
> that earned it — four of those rows (`0.5.0`–`0.8.0`) were written by the
> 2026-08-21 truth-up, which found them missing.
> `test_the_change_log_has_a_row_for_every_minor_up_to_the_current_one` asserts
> the range stays complete as the contract moves.

> **This is still a draft pending agreement with the Adepthood side.** It is
> published in lock-step with `adepthood#950` so both repos implement against
> one agreed surface. Until both sides mark their copy `Accepted`, tool names,
> shapes and version strings here are proposals, not commitments. What changed
> on 2026-08-21 is that the *Creek* half now describes what Creek ships rather
> than what Creek planned; the status stays `Draft` because
> [Open questions](#open-questions-resolve-before-accepted) still carries a
> substantive, unreconciled divergence about intimate transit, and neither repo
> may flip to `Accepted` alone.

> **Sibling document (2026-07-31, #1072).** Adepthood also reaches Creek over
> a second, HTTP/JSON application adapter, `/v1`, documented separately in
> [`2026-07-31-adepthood-http-application-api.md`](./2026-07-31-adepthood-http-application-api.md)
> (status `Accepted (Creek side)`). Both adapters call the same
> `creek_mcp.tools.*` implementations and share one `contract_version` /
> `ontology_version`; this document remains the record for the MCP **agent**
> adapter described below, and does not itself change status as a result.

## Purpose

The Adepthood app reaches a user's local Creek vault to: read and write journal
content, classify it against the shared APTITUDE/Wavelength ontology, request
Higher-Self "margin note" reflections on a single entry, and read a per-frequency
balance ("wheel") for the Map. This contract enumerates the capabilities
Adepthood depends on, maps each to a Creek MCP tool, and fixes the
privacy/care/auth/transport semantics both sides build against.

Creek's existing MCP surface and registration are documented in
[`creek-tools/docs/mcp.md`](../../creek-tools/docs/mcp.md); this contract is the
cross-repo view layered on top of it. Where the two disagree, `docs/mcp.md`
describes *what ships today* and this contract describes *what the two repos have
agreed to*.

## Transport

Both transports ship and the choice is made at server start, by
`creek-tools-mcp --transport`. The table is machine-checked against the
argument parser's own published choices.

<!-- capability-set: mcp-transports -->
| `--transport` | What it is | Auth | Remote tier cap |
|---|---|---|---|
| `stdio` (default) | JSON-RPC over stdio; the consumer launches the server as a child process and no socket is bound. | None. Whoever can spawn the process is the operator. | None remote. A local caller is held to `open` and `personal` too, unless the owner starts the server with `--allow-intimate`. |
| `network` | Authenticated **streamable-HTTP**. Binds `--host`/`--port` (default `127.0.0.1:8000`) and serves `server.run(transport="streamable-http")`. The same server is also mounted at `/mcp` inside every `/v1` process (#1962); see [Agents over `/mcp`](#agents-over-mcp-epic-1961). | **Required.** Per-consumer bearer tokens from `CREEK_MCP_CONSUMER_TOKENS`, Adepthood-issued OAuth access tokens when `CREEK_MCP_RESOURCE_URL` and `CREEK_MCP_AUTHORIZATION_SERVER` are set (#1963), or both; the process refuses to start with neither. A non-loopback `--host` additionally requires `--tls-cert`/`--tls-key`. | `open` and `personal` only. See [Tier ceiling semantics](#tier-ceiling-semantics). |
<!-- /capability-set -->

Code: `creek_mcp/server.py` — the `--transport` argument and its
`--host`/`--port`/`--tls-cert`/`--tls-key` companions in `_build_arg_parser`;
`_serve_network`, which calls `server.run(transport="streamable-http")`;
`DEFAULT_MCP_NETWORK_PORT = 8000`; `_network_credentials`, which refuses to
serve `network` with neither `CREEK_MCP_CONSUMER_TOKENS` nor an OAuth issuer
(#1963); and the `main` branch that calls `_require_transport_confidentiality`
before binding.

This supersedes the original draft's "there is no network listener … remote is
out of scope for this contract version, being decided in #755". **#755 is
closed**: it landed the network transport, the per-consumer bearer model and the
remote tier cap together, precisely because none of the three is safe without
the other two.

**The handshake reports which of these two it is on.** `creek.handshake`
returns `"transport": "stdio"` or `"transport": "network"` — the same
`--transport` value the `main` branch above dispatches on, threaded through
`build_server(transport=...)` (no default) into `handshake_tool`. Until #1583 it
was a module-level `TRANSPORT = "stdio"` literal emitted unconditionally, so a
consumer connected over streamable-HTTP was told it was on stdio; that defect is
fixed and the constant is gone. `creek_mcp.policy.Transport` is now the only
place the two channel names are written down, and `_build_arg_parser`'s
`--transport` choices read it too, so the flag and the field cannot drift apart
again.

The same fix narrowed `tier_model.ceilings`: a `network` handshake advertises
`creek_mcp.policy.REMOTE_ADMITTED_CEILINGS` (`open`, `personal`) rather than all
four `TierCeiling` members, so the menu a remote consumer is shown is the one
`admitted_ceiling` will actually serve. A `stdio` handshake offers the same two,
or all four when the owner started that server with `--allow-intimate`.

## Consumer identity & auth model

| Mechanism | Env var | Enforced? | Purpose |
|---|---|---|---|
| Consumer identity (local stdio) | `CREEK_MCP_CONSUMER` | **No — audit-only** | Tags every audit-log entry so calls from `claude-code` vs `crawdad` vs an Adepthood consumer are distinguishable. Free-form string; defaults to `unknown`; read once at server start (`_consumer_from_env`, `server.py`). It grants and denies nothing. |
| Consumer identity (network) | *(none — from the bearer token)* | **Yes — it is the credential** | A network call is audited under the consumer its bearer token names, resolved **per call** from the request-scoped access token (`_caller_identity` → `CallerIdentity(consumer=token.client_id, is_remote=True)`). `creek_mcp/policy.py:effective_consumer` returns that consumer for a remote call and **raises** when a remote identity names none, rather than falling back to the local default. |
| Consumer auth (network) | `CREEK_MCP_CONSUMER_TOKENS` | **Yes — constant-time compare** | `consumer=token` pairs. `ConsumerTokenVerifier.verify_token` compares the supplied bearer against every known token with `hmac.compare_digest` over UTF-8 bytes and returns an `AccessToken` whose `client_id` **is** the consumer name. Duplicate consumer names and shared token values are refused at load; a rotation window is announced on stderr. There is no anonymous access in network mode. |
| Consumer identity & auth (OAuth agent, network) | `CREEK_MCP_RESOURCE_URL`, `CREEK_MCP_AUTHORIZATION_SERVER` (both non-secret) | **Yes — a verified JWT** | An agent a person connected through Adepthood presents an access token Adepthood issued (#1963). `creek_mcp/agent_tokens.py::JwtAgentTokenVerifier` accepts it only when its signature verifies against the issuer's JWKS and its `iss`, single-string `aud` and lifetime hold; its `sub` becomes the consumer and its `scope` claim the grants. On a managed vault `sub` must also equal the vault's own consumer identity. See [Agents over `/mcp`](#agents-over-mcp-epic-1961). |
| Elevated operations | `CREEK_MCP_ELEVATED_TOKEN` | **Yes — constant-time HMAC compare** | Gates the destructive `creek.purge.*` family only ([`creek_mcp/auth.py`](../../creek-tools/creek_mcp/auth.py)). Fails closed when either side is empty. Adepthood is **not** expected to hold this token; purge is out of the Adepthood surface, and a per-consumer bearer alone does not satisfy it. |

An Adepthood consumer on **stdio** SHOULD set `CREEK_MCP_CONSUMER=adepthood` so
its traffic is attributable. An Adepthood consumer on the **network** transport
does not set it at all: its identity is whatever name its token was registered
under, and that name reaches the audit log without the client being able to
choose it. This supersedes the original draft's "a capability-bearing
consumer-auth model … is part of #755, not this version."

> **Residual, deliberately not claimed closed:
> [#1100](https://github.com/Geoffe-Ga/Creek-Vault/issues/1100) is open.** A
> *blank* consumer `client_id` is not refused at the verifier boundary.
> `load_consumer_tokens` drops blank consumer names, so only a custom
> `token_verifier` passed to `build_server` can produce one, and
> `effective_consumer` deliberately returns `""` rather than raising mid-dispatch
> (raising there would skip the audit entry for the very call whose attribution
> is suspect — the reasoning is recorded in `creek_mcp/policy.py`). Do not read
> this section as "the verifier boundary is fully closed".

## Agents over `/mcp` (epic #1961)

Epic [#1961](https://github.com/Geoffe-Ga/Creek-Vault/issues/1961) lets a person
connect an agent they already run — OpenClaw, Claude Code, a ChatGPT or Claude
connector — to their own vault, with Adepthood as the OAuth 2.1 authorization
server and the vault as the resource server. Adepthood's half of the same
agreement — the access-token claim set, `sub`, refresh rotation, the key set and
revocation timing — is recorded in Adepthood's
[`docs/creek-vault-mcp-contract.md`, "Vault-agent access tokens"](https://github.com/Geoffe-Ga/adepthood/blob/main/docs/creek-vault-mcp-contract.md#vault-agent-access-tokens-adepthood-owned),
and the plain-words copy for each grant in its
["Agent grants in plain words, and the Settings list"](https://github.com/Geoffe-Ga/adepthood/blob/main/docs/creek-vault-mcp-contract.md#agent-grants-in-plain-words-and-the-settings-list-adepthood-owned);
neither is restated here. What a person pastes into each client is in
[`creek-tools/docs/mcp.md`, "Agents"](../../creek-tools/docs/mcp.md#agents-connecting-openclaw-claude-code-or-chatgpt-to-a-vault-1961).

None of the agent surface below moved the contract minor on its own: #1962 to
#1967 shipped while `0.21` was current, and `0.22.0` (#1968) was cut after them,
so a `0.22` server carries all of it. See the documentation row of 2026-10-24 in
the [change log](#change-log).

### `/mcp` on managed vaults

Every process that serves `/v1` — `creek-tools-api`, the container image and the
Fly vault Machine — also serves this MCP server at exactly `/mcp`
(`creek_mcp/mcp_path.py::MCP_PATH`) on the same port and TLS listener (8823 in
the image), built over the same tool registry, verifier and `/v1` job runtime
(`creek_mcp/httpapi/mcp_mount.py`). MCP negotiates its own protocol revision, so
`/mcp` reads neither `X-Creek-Contract-Version` nor `X-Creek-Tier-Ceiling`; the
ceiling is each tool's `privacy_tier_ceiling` argument and the remote cap
applies unchanged. On Fly, one public edge (`https://<pilot-app>.fly.dev`) fronts
every managed vault: it selects the vault realm for the `/mcp` subtree and the
two metadata paths below (`creek_mcp/provisioning/pilot_control.py`), and the
replay router replays `/mcp` to the owner's Machine — by the per-allocation
routing credential, or, given `--oauth-authorization-server`, by an agent
token's verified `sub` (`creek_mcp/httpapi/routing.py`).

**Each managed vault can have a resource URL of its own (#2002, #2003,
#2004).** With `--per-allocation-mcp-resource`, a new allocation is given
`https://<pilot-app>.fly.dev/a/<slug>/mcp`
(`creek_mcp/provisioning/models.py::allocation_mcp_resource_url`), and the edge
routes that exact path and its RFC 9728 metadata path. A token minted for one
vault's address is then refused at every other vault, at the edge and at the
Machine. The switch is off by default. An allocation made without it, or not yet
rolled to its own address, uses the edge's `https://<pilot-app>.fly.dev/mcp`,
which such allocations share, until the operator adds
`--refuse-shared-mcp-audience`. The order to do that in is in
[`creek-tools/docs/provisioning-control-plane.md`](../../creek-tools/docs/provisioning-control-plane.md#rolling-every-allocation-off-the-shared-audience-2004).
Under either address the Machine pins `sub` to its own consumer identity, so it
accepts no one else's token.

**Provisioning writes the settings (#1974, closed by #1983).** The Machine
reads `CREEK_MCP_RESOURCE_URL` and `CREEK_MCP_AUTHORIZATION_SERVER` from its
environment. Given `--oauth-authorization-server`
(`CREEK_PILOT_OAUTH_AUTHORIZATION_SERVER` on the pilot,
`creek_mcp/provisioning/pilot_cli.py`), the control plane stores both per
activation in its encrypted bundle and writes them into every vault Machine it
provisions from then on (`creek_mcp/provisioning/worker_cli.py::mcp_oauth_settings`,
`creek_mcp/provisioning/fly.py`). The shared resource is the handed-off `/v1`
vault URL with `/v1` replaced by `/mcp`
(`creek_mcp/provisioning/models.py::mcp_resource_url`), and a per-allocation one
adds that vault's slug, as above; the issuer is stored
verbatim. Provisioning does not write `CREEK_MCP_JWKS_URL`, which stays an
optional override (`creek_mcp/oauth_resource.py::JWKS_URL_ENV`). Machine
verification stays exact per activation, so an allocation provisioned before
#1974 keeps its legacy environment, keeps routing, and still refuses agent
tokens on `/mcp` (serving only its static consumer credential there) until an
operator rolls it with `--roll-mcp-oauth REQUESTER CONSUMER` while its Machine
is stopped (`creek_mcp/provisioning/mcp_oauth_rollout.py`). The procedure is in
[`creek-tools/docs/provisioning-control-plane.md`](../../creek-tools/docs/provisioning-control-plane.md#mcp-oauth-settings-per-activation-1974).

### OAuth resource metadata

With both settings present (`creek_mcp/oauth_resource.py`), the vault publishes
RFC 9728 protected-resource metadata at `/.well-known/oauth-protected-resource/mcp`
and at the root-level fallback `/.well-known/oauth-protected-resource`:

```json
{"resource": "<CREEK_MCP_RESOURCE_URL>",
 "authorization_servers": ["<CREEK_MCP_AUTHORIZATION_SERVER>"],
 "scopes_supported": ["vault:read", "vault:desk", "vault:journal", "vault:pipeline"],
 "bearer_methods_supported": ["header"]}
```

A `/mcp` request with no token, or one the vault refuses, is `401` with
`WWW-Authenticate: Bearer error="invalid_token", resource_metadata="<metadata URL>",
scope="vault:read vault:desk"`; a verified token whose `scope` names no grant is
`403` with `error="insufficient_scope"`. The `scope` in the challenge is
`creek_mcp/policy.py::DEFAULT_GRANTS`. A token is accepted only when it is signed
`RS256` or `ES256` by a key the issuer's JWKS publishes under its `kid`, its
`iss` equals the configured issuer, its `aud` is **one string** exactly equal to
`CREEK_MCP_RESOURCE_URL`, and `exp`/`iat` (and `nbf` when present) hold within
30 s. The token is never forwarded to any provider, pool or Drive request. The
handshake's `auth` field reads `oauth` on such a vault.

`scopes_supported` lists all four grants, so a client that requests whatever the
metadata advertises asks for all four unless it is pinned. Both OpenClaw and
Claude Code did that on 2026-10-24; the client recipes pin the default.

### Grant names

Four grants, defined in `creek_mcp/policy.py` (`Grant`, `TOOL_GRANTS`) and
spelled identically in a static token's grant suffix
(`consumer=<token>@vault:read+vault:desk`) and an access token's `scope` claim,
which `creek_mcp/policy.py::granted_by_scopes` reads the same way:

| Grant | Tools |
|---|---|
| `vault:read` | `creek.handshake`, `creek.state.read`, `creek.wheel`, `creek.mine`, `creek.classify.entry`, `creek.lint` |
| `vault:desk` | `creek.draft`, `creek.author`, `creek.reflect`, `creek.save`, `creek.jobs.read` |
| `vault:journal` | `creek.journal`, `creek.upload` |
| `vault:pipeline` | `creek.classify`, `creek.link`, `creek.compile`, `creek.report`, `creek.skills.refresh`, `creek.ingest`, `creek.redact.scan`, `creek.state.render` |

`tools/list` answers with only the tools a caller's grants admit, so the
handshake's `capabilities` is the caller's own profile. A call outside it is
refused before dispatch with one constant reason and audited as refused under
the tool name only. `creek.purge.*` is in no grant. An unrecognised scope confers
nothing, and `creek:ungated` in an access token is ignored. A static consumer
with no suffix stays *ungated* — the pre-#1964 reach, including writes — which is
how the Adepthood service bearer keeps working.

### `creek.jobs.read` and the long-call envelope

`creek.draft` and `creek.author` answer synchronously within
`CREEK_MCP_SYNC_DEADLINE_SECONDS` (default `90`), and otherwise with
`{status: "accepted", tool, tier_ceiling, job_id, state: "running"}` while the
same worker keeps composing (`creek_mcp/composition_jobs.py`). A client that sent
a `progressToken` receives one `notifications/progress` per stage, carrying the
stage name only. `creek.jobs.read(job_id)` returns
`{status: "ok", tool, tier_ceiling, job_id, state}`, `state` one of `queued` /
`running` / `succeeded` / `failed`, plus a content-free `result` once it has
succeeded (`creek_mcp/tools/jobs.py`). The job is bound to the consumer it was
audited under, one long call runs per consumer across `/mcp` and `/v1`, and any
id the caller does not own reads as `unavailable`. The synchronous `creek.draft`
envelope gained `source_count` and `voice_guard_status`. `creek.jobs.read` is in
`vault:desk` and, like `creek.draft` and `creek.author`, outside the Adepthood
capability table above, which records the tools Adepthood's backend calls.

### Per-agent attribution

The consumer an OAuth call is audited under is the RFC 9068 `client_id` claim
verbatim (#1976). Adepthood already mints it in every access token
(adepthood#3533), and joins the activity row directly to `agent_grant.client_id`,
including CIMD metadata URLs. Each agent has its own audit stamp and job owner
even when two tokens share a managed vault's pinned `sub`. The verified `sub`
continues to select the person's vault at the edge and satisfy the managed
vault's subject pin; it never grants a tool. Grants still come only from `scope`.
A static-token agent retains its configured consumer name.

The claim must be a non-blank string of 1–256 characters, with no ASCII control
character (`U+0000`–`U+001F` or `U+007F`), and is never trimmed or truncated.
Missing or invalid means refused, without a legacy subject fallback; obtain a
fresh issuer token by refreshing or signing in again. Historical audit entries
retain their original subject-only stamp. This stays within `GET /v1/agent-activity`'s existing
`consumer` pattern and bound at `0.22.0`, so no contract minor changes.

## Privacy gate and care gate — who enforces what

- **Privacy gate — enforced Creek-side (server), at the MCP boundary.** Every
  non-purge tool takes a `privacy_tier_ceiling` parameter
  (`TierCeiling`, default `OPEN`). Reads above the ceiling are refused and writes
  above the ceiling are **refused, not silently downgraded**
  ([`creek_mcp/tier_ceiling.py`](../../creek-tools/creek_mcp/tier_ceiling.py)).
  See [Tier ceiling semantics](#tier-ceiling-semantics). This is the same single
  boundary that already serves Claude Code and CrawDad — Adepthood does not get a
  side door.
- **Care gate — enforced on both sides. Creek's half ships.**
  [#753](https://github.com/Geoffe-Ga/Creek-Vault/issues/753) is closed:
  `creek.reflect` is registered with `care_guard=acute_distress_guard`
  (`server.py`), and `creek/care/guardrail.py` supplies the two halves. An entry
  matching the guard's narrow acute-intent patterns returns
  `{status: "escalate", tool, tier_ceiling, reason: "acute_distress_markers",
  care_signal: CARE_SIGNAL}` and **the model is never called**; `CARE_POLICY` is
  additionally woven into the reflection prompt
  (`creek_mcp/tools/reflect.py`). This supersedes the original draft's "not
  modelled in Creek code today … the care gate is the consumer's
  responsibility."

  **What Creek's half is not.** The guard matches four literal first-person
  imminent-intent phrasings and is biased toward false negatives by design, so
  paraphrase, typos and non-English phrasing pass through it. Its own source
  says so: *"Adepthood runs the primary acute pre-check; this is Creek's
  safe-by-construction backstop."* Adepthood remains the primary care gate. The
  ordering matters too — the read-side ceiling check runs **above** the care
  seam, so an unadmitted read is refused rather than escalated, because an
  `escalate` reply would otherwise be a one-bit oracle telling a caller who
  cannot read a fragment that it carries distress markers.

## Capabilities → MCP tools

Every row names a tool that is registered today. The table is machine-checked
in both directions against `build_server(...).list_tools()`: a row naming an
unregistered tool fails, and a newly registered Adepthood-surface tool with no
row fails. The word *Planned* is not permitted on a row whose tool is
registered.

<!-- capability-set: mcp-capability-tools -->
| Capability Adepthood depends on | MCP tool | Status | Reference |
|---|---|---|---|
| Handshake / capabilities (+ contract & ontology version, tier model) | `creek.handshake` | **Ships** | [#750](https://github.com/Geoffe-Ga/Creek-Vault/issues/750) |
| Journal entry → fragment, idempotent by `external_id` | `creek.journal` | **Ships** | [#754](https://github.com/Geoffe-Ga/Creek-Vault/issues/754) |
| Ingest one source **file path** into fragments | `creek.ingest` | **Ships** | — |
| Upload one document's bytes, staged and ingested | `creek.upload` | **Ships** | [#1023](https://github.com/Geoffe-Ga/Creek-Vault/issues/1023) (contract `0.3.0`) |
| Classify existing fragments | `creek.classify` | **Ships** | — |
| Read one fragment's persisted classification (frequency, phase, tier, provenance) | `creek.classify.entry` | **Ships** | [#874](https://github.com/Geoffe-Ga/Creek-Vault/issues/874) (contract `0.13.0`) |
| Reflect — Higher-Self margin notes on one entry | `creek.reflect` | **Ships** | [#751](https://github.com/Geoffe-Ga/Creek-Vault/issues/751) |
| Wheel — per-frequency balance read for the Map | `creek.wheel` | **Ships** | [#752](https://github.com/Geoffe-Ga/Creek-Vault/issues/752) |
<!-- /capability-set -->

Two capabilities that belong to the Adepthood surface are **not** MCP tools and
so are not in the table above: the tier ceiling is a parameter on every tool
(see [Tier ceiling semantics](#tier-ceiling-semantics)), and `drive-connector`
— the read-only Google Drive connector published at contract `0.9.0` — exists
only as three `/v1` HTTP routes, documented in the sibling ADR. The `upload`
capability arrived as an MCP tool at contract `0.3.0` and was published on
`/v1` at `0.8.0`.

The original draft's preamble promised that "sections describing tools that do
not exist yet are explicitly labelled *Planned* with their tracking issue."
**No section of this document is labelled *Planned* any more**, because every
tool it describes is registered. The promise is kept by the machine check
rather than by the sentence: if a future capability is added to this table
before its tool exists, the test fails.

### Handshake / capabilities — `creek.handshake`

A read-only, LLM-free tool that lets a consumer discover, in one call: whether a
vault is present (`available`), the **contract version** and **ontology
version** (both from `creek_mcp/contract.py`), the **tier model** (the
`TierCeiling` ceilings and the INTIMATE-never-egresses guarantee), and the
**capabilities** list — the names of the tools actually registered, sourced live
from `server.list_tools()` so it cannot drift. Adepthood calls this first to
confirm both sides speak the same contract before any read/write.

The example below is the **`stdio`** handshake, and is machine-checked twice
over: its `contract_version` and `ontology_version` must equal the runtime
constants, and its **key set** must equal the key set of a real
`handshake_tool(...)` call, so a field added to or removed from the handshake
cannot sit undocumented here. One of its *values* varies with the transport — a
`network` handshake reads `"transport": "network"` — and `ceilings` varies with
the owner's `--allow-intimate`; the paragraph after the fence says how.

<!-- capability-set: handshake-example -->
```json
{
  "status": "ok",
  "tool": "creek.handshake",
  "tier_ceiling": "open",
  "server": "creek-tools-mcp",
  "transport": "stdio",
  "auth": "none",
  "available": true,
  "contract_version": "0.69.0",
  "ontology_version": "aptitude-wavelength/2026-05-23",
  "tiers": ["open", "personal", "intimate"],
  "tier_model": { "ceilings": ["open", "personal"],
                  "default": "open", "intimate_never_egresses": true },
  "capabilities": ["creek.classify", "creek.handshake", "creek.ingest", "..."],
  "request_key_providers": []
}
```
<!-- /capability-set -->

`tiers` is the tiers *content* can hold (`PrivacyTier` minus `unclassified`).
`tier_model.ceilings` is what a *caller* may request **on this server**: `open`
and `personal`, which is `REMOTE_ADMITTED_CEILINGS` verbatim, or all four
`TierCeiling` members over `stdio` when the owner started the server with
`--allow-intimate`. On `/v1` only those two are constructible at all — see below. Since
#1583 the field no longer advertises the two ceilings a remote caller would be
refused before dispatch.

`transport` names the channel this server was started on — `stdio` or `network`,
per [Transport](#transport) — and since #1583 it is live rather than a constant.
It answers "which channel am I on?", which is not the same question as "am I
capped?": the cap is decided per call from `CallerIdentity.is_remote` and, for a
local caller, the owner's `--allow-intimate`, both asserted by the adapter, and a consumer that wants to know what it may request should
read `tier_model.ceilings` above rather than infer it from this field.

`auth` (#1963) names how this server's callers authenticate: `oauth` when the
vault is an OAuth 2.1 resource server for an issuer (`CREEK_MCP_RESOURCE_URL`
and `CREEK_MCP_AUTHORIZATION_SERVER` set; agents present Adepthood-issued JWTs
whose audience is this vault's MCP URL, and static consumer tokens keep
working beside them), `bearer` when only static consumer tokens are accepted,
and `none` on the local `stdio` server, which authenticates nobody.

`request_key_providers` (#1967, ADR-0015) names the vendors whose
writer-supplied key this server would spend on `creek.draft`, `creek.author`
and `creek.reflect`: `["anthropic", "openai"]` on a managed vault served over
`network`, `[]` on a self-connected vault and always `[]` over `stdio`, which
carries no headers. It mirrors `GET /v1/capabilities`. An agent that cannot
send `X-Creek-Provider` and `X-Creek-Provider-Key` — or that is told `[]` —
should read generation on this vault as pool-or-local only. A malformed pair
on one of those three tools is a `status: "refused"` envelope carrying `/v1`'s fixed
`invalid_request` message, and neither header value is echoed or audited. A
successful answer from those tools carries `inference_source` — the same closed
label `/v1` publishes — and a `creek.draft` stamps it into the saved draft's
frontmatter; it is absent when no route was recorded.

### Journal entry — `creek.journal`

`creek.journal(content, external_id, timestamp=None, tier=None,
privacy_tier_ceiling)` is the **entry → fragment** path Adepthood wants: no file
path, an `external_id` that makes the call idempotent, and a required `tier`.
It returns
`{status, tool, tier_ceiling, external_id, fragment_id, action, tier, warnings[]}`,
where `action` distinguishes a create from an update and `warnings` is
deliberately the *ceiling-safe* advisory channel — the operator-facing warning
channel interpolates real vault fragment ids the caller's ceiling may not admit,
so it does not cross this boundary (`creek_mcp/tools/journal.py`).

This supersedes the original draft's "a dedicated path is planned in #754";
#754 is closed. **Adepthood should call `creek.journal`, not `creek.ingest`,
for journal entries.**

### Ingest a file — `creek.ingest`

`creek.ingest(source_type, input_path, privacy_tier_ceiling)` remains the
separate, file-path tool: it ingests a single source file into fragments and
returns
`{status, tool, tier_ceiling, written, errors[], affected_fragment_ids[], created_tier}`.
Writes are subject to the write-side tier ceiling: a consumer at `ceiling=open`
cannot create `personal`/`intimate` fragments (the call is refused).

### Upload — `creek.upload`

`creek.upload(filename, content_base64, external_id, timestamp=None, tier=None,
privacy_tier_ceiling)` stages one document's base64 bytes under
`00-Creek-Meta/adepthood/uploads/`, routes it to an ingestor by extension, and
ingests it through the `upload` ledger so the staged bytes carry an `origin_key`
and fall inside the RTBF purge sweep (contract `0.3.0`, #1023).

**`tier` is required**, exactly as on `creek.journal`, since contract `0.7.0`
(#1494). The `None` in the signature is not a default tier: omitting it is
refused before anything is staged, ingested or audited, with the shared
`TIER_REQUIRED_REASON` (`creek_mcp/tools/upload.py`). It returns `warnings`
alongside its counts since contract `0.5.0` (#1372) — the same ceiling-safe
advisory channel described under [`creek.journal`](#journal-entry--creekjournal).

### Classify — `creek.classify` and `creek.classify.entry`

Two tools, deliberately kept apart. **`creek.classify` is the corpus-maintenance
pass**: whole-vault, idempotent, resumable, and it takes no fragment selector.
**`creek.classify.entry` is the per-entry read**: it addresses one fragment by id
and computes nothing. Folding the read into the pass would blur an operation that
rewrites every fragment's frontmatter into a lookup that rewrites none.

`creek.classify(method="rules", force=False, retier=False, privacy_tier_ceiling)`
re-classifies existing fragments (`rules` is offline/local; `llm` requires
consent). `retier`, added at contract `0.10.0` (#1570), re-derived a recorded
privacy tier; since 2026-12-23 it is accepted and ignored, and `retiered` is
always `0`, because the tier is the owner's (ADR-0021). It returns counts:

```
{total, classified, preserved_manual, preserved_llm, llm_call_failed,
 privacy_tiers_assigned, retiered, praxis_marked, tags_extracted,
 healed_unearned_llm, withheld_above_ceiling, errors[]}
```

Since contract `0.42.0` (#2156) an `llm` pass is the model's verdict or
nothing: every eligible fragment goes to the model, `skipped_high_confidence`
is gone with the rules short-circuit it counted, and `llm_call_failed` counts
fragments whose call produced nothing and were left as they were — disjoint
from `classified`, never written with a rules verdict.
Since contract `0.43.0` (#2158) `praxis_marked` counts the model's praxis
raises only: no keyword table runs after the model, so a fragment becomes
`explicit` (and gets a `04-Praxis` page) only on the model's word.

Classification assigns ontology coordinates (frequency, phase, …). It does not
*create* a privacy tier out of nothing, but the tier pass does run: it assigns
`personal` where no tier was recorded, and never changes one that is.

`creek.classify.entry(entry_ref, privacy_tier_ceiling)` returns the
classification the named fragment **already carries on disk**, as exactly eight
keys: `{status, tool, tier_ceiling, entry_ref, frequency, phase, privacy_tier,
classification_method}`. Every value is a non-null string; `frequency`, `phase`
and `privacy_tier` read the literal `"unclassified"` when unset, never null and
never omitted.

**Ingest does not classify, and this is where a consumer finds that out.**
`creek.ingest` and `creek.journal` write fragments; neither runs the
frequency/phase classifier. A freshly written entry therefore reads
`frequency: "unclassified"`, `phase: "unclassified"`,
`classification_method: "none"` until a pass runs. That is an honest answer, not
a failure, and the remedy is one call: run `creek.classify` (or
`POST /v1/classifications`, published at contract `0.10.0`), then read again.

`classification_method` ∈ `rules | llm | manual | none` is what makes the answer
legible without out-of-band knowledge. The provenance stamp is written
*unconditionally* by any classify write, even when the verdict is
`unclassified` — so `rules` alongside `frequency: "unclassified"` means *a pass
ran and genuinely could not classify this*, while `none` means *no pass has
run*. The sentinel is `none` and not `unclassified` precisely so those two do
not collapse into one word.

Refusals carry the canonical four keys and one of three reasons, no others:
`entry_ref must not be blank` (a malformed call, refused before any vault read
and without an audit append), `entry_ref not found`, and the generic
above-ceiling reason. The gate compares the fragment's **current persisted**
tier — read through the shared source-tier walk, never a caller-declared tier.
A fragment with no `privacy_tier` at all is `personal`
([ADR-0021](../../creek-tools/docs/architecture/ADR/0021-the-owner-sets-the-privacy-level.md)),
and an explicit `unclassified` ranks with `personal` (#961), so both are
admitted at `privacy_tier_ceiling=personal` and refused at `open`. An id that
resolves to nothing, which includes a fragment whose level nobody can read,
fails closed to `intimate`.

There is **no per-fragment classify-and-write**, and that is a decision rather
than an omission: it would be a new mutation surface sitting awkwardly beside
the whole-vault, no-selector commitment above, and it would need its own
escalate-only privacy argument. The pass remains the only way to *change* a
classification.

### Reflect — `creek.reflect`

`creek.reflect(content=None, entry_ref=None, privacy_tier_ceiling)` produces
anchored **Higher-Self margin notes** on a *single* entry — short second-person
reflections in the user's own ontology language, bound to spans of the entry.

Four statuses, all observable:

| `status` | When | Payload |
|---|---|---|
| `ok` | Notes were produced | `{tool, tier_ceiling, routed_tier, notes[], essay_grounded: false}`, plus `essay` when the model wrote one |
| `empty` | The model returned nothing usable | Same shape, `notes: []` |
| `escalate` | The care guard matched | `{tool, tier_ceiling, reason: "acute_distress_markers", care_signal}` — no model call |
| `refused` | No entry content, `entry_ref` not found, or the entry's tier exceeds the ceiling | `{tool, tier_ceiling, reason}` |

`essay_grounded` is always `false` and says so on the wire: `essay` is free
model prose and is **not** verbatim/grounding-checked the way `notes[].quote`
is. A client must not treat it as grounded.

A reflection is read beside at most three of the owner's own past notes
([ADR-0022](../../creek-tools/docs/architecture/ADR/0022-reflections-read-beside-past-notes.md)).
On the MCP tool, a note that remembers one also carries `past_note`:
`{id, title, written_on, relation, quote}`, its `quote` checked verbatim against
the passage that was sent, and `past_notes_unavailable: true` says the fragment
index could not answer. `POST /v1/reflections` publishes
both from contract `0.63`.

#### The compiled layer on the reflection surface (contract `0.9.0`, #873)

Since contract `0.9.0`, an `ok`/`empty` reflection may additionally carry two
**optional** fields naming the compiled structures the reflected entry belongs
to:

| Field | Shape | Bound |
|---|---|---|
| `related_praxis` | `{title, praxis_type, status, excerpt}` | ≤ 3 |
| `related_eddies` | `{title, description, fragment_count, formed}` | ≤ 2 |

Both are **absent** — not present-and-empty — whenever nothing qualifies, so a
consumer written against `0.8` parses an unchanged response in the ordinary
case. `praxis_type` and `status` are closed enums mirroring the vault's own
`PraxisType` / `PraxisStatus` vocabularies.

**These are compiled artifacts, and the tier rule for them is stricter than
for a fragment.** An eddy page's `description` and `fragment_count` are
synthesised *from its members*, and a praxis page is distilled *from* the
fragments its `derived_from` names; neither page carries a `privacy_tier` of
its own, so there is nothing on the page itself to rank. The rule Creek
applies, in `creek_mcp/compiled_pages.py`, is therefore:

> **Provenance authorizes; seeds only select.**

A page is published only when **every** fragment it was compiled from resolves
on disk *and* ranks within the caller's `privacy_tier_ceiling`. A page whose
provenance cannot be enumerated in full — an eddy whose `fragment_count`
exceeds the members that can be found, a praxis naming an id that no longer
resolves, a page declaring no sources at all — is treated as **opaque** and
withheld. "No provenance" is never read as "no sources". The consequence a
consumer should rely on: a remote caller capped at `personal` can never be
handed an eddy compiled from an `intimate` fragment, and cannot distinguish
"no such eddy" from "that eddy was withheld".

Selection reuses the fragment ids the grounding retrieval pass already
resolved, so there is no second embedding sweep and **no new egress path** —
the lookup reads vault markdown and nothing else (ADR-0004).

### Wheel — `creek.wheel`

`creek.wheel(privacy_tier_ceiling)` returns a per-frequency **balance read**
(F1–F10) for the Adepthood Map — how much of the user's classified material
resonates with each APTITUDE frequency — without egressing fragment bodies:

```json
{
  "status": "ok",
  "tool": "creek.wheel",
  "tier_ceiling": "open",
  "total_classified": 412,
  "unclassified": 37,
  "wheel": { "F1": { "name": "Agency", "count": 61, "share": 0.148 }, "…": {} }
}
```

`share` is `count / total_classified` — the fraction of the **classified**
corpus, not of the whole vault — and is `0.0` for every frequency when nothing
is classified. `unclassified` is reported alongside rather than folded in, so a
client can tell "this user is balanced" from "this vault has not been
classified" (`creek_mcp/tools/wheel.py`).

## Tier ceiling semantics

`TierCeiling` is a `StrEnum` with four values, least- to most-permissive:

| Ceiling | Admits content up to tier |
|---|---|
| `open` (default) | open only |
| `personal` | open + personal + unclassified |
| `intimate` | open + personal + intimate |
| `all` | everything |

> **Amendment (2026-07-30, #961):** `unclassified` (untiered) content now
> ranks with `personal`, not `open`. It is content nobody has classified,
> so it needs an explicit `personal` ceiling to be admitted — matching the
> ranking `creek.classify.privacy_filter` has used since #876. Previously
> the MCP ceiling ranked it with `open`, so an `open`-ceiling consumer
> could read untiered content; that is no longer true. Operator remedy: run
> `creek classify` (or `creek process`) to assign every fragment a
> deliberate tier — an `open`-ceiling consumer reads nothing from a vault
> that has been ingested but not yet classified.

- A fragment is admitted only when `rank(tier) <= rank(ceiling)`. **INTIMATE
  (rank 2) is therefore excluded under any ceiling below `intimate`** — this is
  how "INTIMATE never egresses" is enforced: not a special case, but a rank
  comparison applied uniformly to reads and writes.
- **Writes are refused, not downgraded.** A consumer at `ceiling=open` attempting
  to create personal/intimate content gets a structured refusal
  (`{status: "refused", tool, tier_ceiling, reason}`), never a silent tier drop.

### The remote cap — the rule the original draft omitted entirely

The rank comparison above is only half the story, and the missing half is the
load-bearing one. **A remote caller may request only `open` or `personal`.**
`intimate` and `all` are refused *before dispatch*, so intimate content is never
even read for such a call.

<!-- capability-set: remote-ceiling-cap -->
The cap is `REMOTE_ADMITTED_CEILINGS` in `creek_mcp/policy.py`, and it admits
exactly these ceilings for a remote caller:

| Ceiling | Admitted remotely |
|---|---|
| `open` | yes |
| `personal` | yes |
<!-- /capability-set -->

Three properties a consumer should rely on:

- **The refusal is a single constant, `REMOTE_CEILING_REFUSAL_REASON`, not a
  template.** It names no fragment, path, count or requested value, so a remote
  consumer learns nothing from a refusal beyond the published rule it already
  had (#1090). An unrecognised ceiling from a remote caller is refused too —
  never coerced to `open` and dispatched.
- **It is enforced before dispatch**, in `_BoundedFastMCP.call_tool`
  (`creek_mcp/server.py`), which dispatches only on the positive `Admission`
  verdict. A local stdio caller is held to the same two ceilings, refused with
  `LOCAL_CEILING_REFUSAL_REASON`, unless the owner started the server with
  `--allow-intimate`: it is usually an AI assistant that sends what it reads to
  its own provider. No setting lifts the cap over the network.
- **On `/v1` the two forbidden members are not constructible at all.**
  `creek_mcp.api.models.WireTierCeiling` has exactly two members, `open` and
  `personal`, which is why the `/v1` handshake advertises
  `tier_model.ceilings == ["open", "personal"]`. The MCP handshake advertises
  the same two, and all four only on a local server its owner opened.

The original draft said an Adepthood consumer "must explicitly request
`ceiling=intimate` (or `all`), which the user/operator controls". That is true
of a **local stdio** consumer whose operator started the server with
`--allow-intimate`, and false of a remote one, for which no request can reach
intimate content. See
[Open questions](#open-questions-resolve-before-accepted) — this is the
divergence from Adepthood's ratified Decisions (b) and (c), and it is not
resolved here.

> **Naming note (#875/#1094).** Both issues spell this cap
> `_REMOTE_ADMITTED_CEILINGS`; #875 additionally places it at
> `server.py:73-75`, while #1094 names the symbol and cites no file or line.
> **No such symbol exists under that spelling.** The constant is
> `REMOTE_ADMITTED_CEILINGS`, public, at `creek_mcp/policy.py:69`, where it
> moved when #1073 split policy from the MCP adapter so `/v1` could reach the
> same verdict without an MCP request context.
> `test_the_adr_names_the_remote_ceiling_cap_by_its_real_constant` reads the
> fenced `remote-ceiling-cap` block above — not this whole document — and
> asserts that block names the live spelling, cites `creek_mcp/policy.py`, and
> contains no occurrence of the dead one. This paragraph quotes the dead
> spelling deliberately, in order to correct it, and sits outside that fence
> for exactly that reason.

Every tool call (including refusals) is appended to a **body-free, hash-chained**
audit log (`00-Creek-Meta/audit/mcp.jsonl`): argument *summaries* only (long
strings become `{"len": N}`), tagged with the `consumer`, tamper-evident via a
`prev_hash` chain. An intimate body never enters the log.

## Ontology version

The shared vocabulary is Creek's **APTITUDE frequency** axis, defined
canonically in
[`docs/Ontology/creek_ontology_agent_prompt.md`](../Ontology/creek_ontology_agent_prompt.md)
§6.1 and implemented as the single source of truth in
`creek-tools/creek/generate/ontology_glossary.py`, `…/indexes.py`, and
`…/models.py`. Adepthood addresses its counterpart axis as **Aspects** and its
curriculum axis as **Stages**, so the three names are expected to line up
member-for-member — but **that alignment is at the naming layer only; it is
not a semantic identity.** *(Overturned: amended 2026-12-30, below.)* That hedge
is not optional here: it is the ruling
of the Accepted sibling ADR
[`2026-07-31-adepthood-http-application-api.md`](./2026-07-31-adepthood-http-application-api.md)
(*"the F1–F10 ↔ ten-stage numeric coincidence is not a semantic identity"*),
which this draft does not reopen. Concretely, a Creek frequency `share` and an
Adepthood per-stage `fullness` are different quantities under matching names,
and nothing may be projected from one onto the other on the strength of the
name alone.

> **Amended 2026-12-30 (#1094): the ten positions are one set.** The owner
> ruled on 2026-08-21 that `F1..F10`, the APTITUDE Stages, the Aspects of
> Wholeness and the Modes are **one set of ten developmental positions under
> several names**. F1 *is* Stage 1. The ruling is recorded in adepthood's
> [ADR 0004](https://github.com/Geoffe-Ga/adepthood/blob/main/docs/adr/0004-creek-vault-http-application-boundary.md),
> in its note of 2026-08-21, and restated in its
> [contract document](https://github.com/Geoffe-Ga/adepthood/blob/main/docs/creek-vault-mcp-contract.md).
> The paragraph above is kept as the record of what this draft said before.
>
> *Still standing:* Creek's `share` is a fraction of the classified corpus, and
> the `fullness` Adepthood works out from a person's own habits, practice and
> course is a different measurement of the same ten positions. Adepthood owns
> the projection and the rendering; Creek publishes its own count and share and
> names no stage or aspect. A projection rests on the ruling and is joined on
> colour ([open question 7](#open-questions-resolve-before-accepted)), never on
> a name.

> **Unverified from this repo.** Nothing in this repository records
> Adepthood's Aspect or Stage definitions, names, or ordering. The
> member-for-member alignment above is Adepthood's record (`adepthood#950`,
> and the ruling the amendment cites), mirrored here; it is not something
> Creek's own sources can show. Only the Creek half — the frequency axis of
> §6.1 and its implementation — is verifiable in-tree.

`ONTOLOGY_VERSION` **is** a code constant:
`creek_mcp/contract.py` holds `ONTOLOGY_VERSION: Final[str] =
"aptitude-wavelength/2026-05-23"`, dated to the last canonical change — the
frequency-naming decision
([`2026-05-23-frequency-naming.md`](./2026-05-23-frequency-naming.md), ONTOLOGY-001/#265).
Both surfaces publish it: the MCP handshake
(`creek_mcp/tools/handshake.py`) and `GET /v1/capabilities`
(`creek_mcp/httpapi/capabilities.py`), the latter at every status, so a client
can renegotiate against a server whose vault does not exist yet. Both sides
MUST treat a mismatch in this string as "renegotiate the contract".

This supersedes the original draft's "there is no ontology version constant in
code today … a follow-up may promote it". #750 shipped, and the promotion
happened with it; the doc and the wire now agree mechanically, and the header
fence at the top of this document is asserted against the constant on every
test run.

### Frequencies (F1–F10)

| Code | Canonical name | Core theme |
|---|---|---|
| F1 | Agency | Survival, intentional action, willpower, initiative |
| F2 | Receptivity | Kinship, receptivity to pleasure and Source, surrender, trust |
| F3 | Self-Love / Power | Self-love as the foundation of healthy power |
| F4 | Community Love / Conformity | Community love, devotion, moral grounding, hierarchy |
| F5 | Achievism | Innovation, analysis, goal-setting, material success |
| F6 | Pluralism | Empathy, inclusivity, embodied connection, shadow work |
| F7 | Integration | Systems thinking, synthesis, holistic understanding |
| F8 | True Self / Transcendence | Higher self, monad, gnosis, transcendent pattern recognition |
| F9 | Unity | Source connection, cosmic harmony, non-dual awareness |
| F10 | Emptiness | Impermanence, no-self, egolessness |

### Wavelength phases

`rising → peaking → withdrawal → diminishing → bottoming_out → restoration`
(plus `unclassified`). A six-phase rise-and-fall cycle; an entry sits at one
phase.

**Neither Wavelength axis is that shared vocabulary.** This is the confusion
worth guarding against, and it has already produced wrong text in both repos —
first as *"= Wavelength phases"*, then as *"= Wavelength Modes"*. §7 of the
ontology prompt defines the Archetypal Wavelength, and it is a *different*
subject from §6.1: §7.1 gives the phases, §7.2 the Modes. Both are axes the
frequency vocabulary is classified *along*, not other names for it:

- **Modes** — the five functional stances §7.2 names (Inhabit, Express,
  Collaborate, Integrate, Absorb), each paired with a Do/Feel orientation.
  §7.2 gives Clear Light (F10) a sixth, Be, which has no orientation and which
  the classifier does not record; `creek.models.Mode` implements the
  same five (plus `unclassified`). A bare Mode *groups* frequencies — Beige and
  Purple are both Inhabit — so it cannot be one of them.
- **Phases** — the six-part rise-and-fall cycle above. A phase is where in that
  cycle an entry sits, not which frequency it is.

Ten, five, six: three axes, three cardinalities. Cardinality is used here in
one direction only. A *differing* count is enough to rule an axis out — a
ten-member list is not a five- or six-member one, which is what disqualifies
both Wavelength axes. A *matching* count proves nothing: **shared cardinality
is not evidence of identity.** That is the reasoning error that put the wrong
axis into these ADRs in the first place, and it is the same error the sibling
ADR names when it refuses to read the F1–F10 ↔ ten-stage coincidence as a
semantic identity — which is why the frequency/Aspect/Stage alignment above
stays a naming-layer claim rather than being argued from ten-ness. *(Amended
2026-12-30: the rule that a matching count proves nothing stands. The alignment
is no longer a naming-layer claim, because the owner ruled on it and not because
both lists have ten members.)*

**Where the Modes stand in that ruling.** The Mode that names one of the ten
positions is a stance together with its orientation: Inhabit (Do) is Beige,
Inhabit (Feel) is Purple, and so on up to Absorb for Ultraviolet and Be for
Clear Light. §7.2 gives each frequency exactly one. Creek's
`wavelength.mode` field holds the bare stance, and the model reads it from the
text apart from the frequency, so the field is never a key for a position. The
phases are outside the ruling altogether.

## Open questions (resolve before `Accepted`)

The original draft carried five. Four of them are answered in code and have
been folded into the body above: the ontology version **is** a constant; Creek
**does** enforce the care guardrail; the remote transport and per-consumer auth
**shipped**; and both the reflect and wheel return shapes are implemented, with
their `/v1` counterparts hash-pinned as JSON Schemas in the committed
`docs/contracts/adepthood-v1/` bundle. What remains is genuinely open, and
listing it explicitly is the point — none of it is resolved by omission.

1. **Intimate transit — the substantive divergence. Neither side wins here.**
   Adepthood's ratified contract Decision (b) expects attestation-gated
   INTIMATE writes (ciphertext-only transit, enclave attestation returned via
   an `attestation` field on the handshake) and Decision (c) an
   end-to-end-encrypted reflection channel. **Creek's shipped answer is a flat,
   unconditional refusal**: `REMOTE_ADMITTED_CEILINGS` admits only
   `open`/`personal` for any remote caller, `_BoundedFastMCP.call_tool` refuses
   before dispatch, the handshake returns **no `attestation` field**, and
   `/v1`'s `WireTierCeiling` cannot express `intimate` at all. The two contracts
   are consistent *today* only because Adepthood skips the vault pre-call for
   intimate entries — which is a behaviour, not an agreement. **Neither
   document may flip to `Accepted` until this is reconciled**, and neither may
   silently adopt an end-state: a doc that quietly ratifies either answer is
   worse than a stale one.

2. **#757 is closed, and what it shipped points the other way.**
   [#757](https://github.com/Geoffe-Ga/Creek-Vault/issues/757) — the
   confidential-hosting epic #1094 named as owning the confidential path — is
   **CLOSED**, so "blocked on #757, until it lands" is no longer the right
   frame, and "no attestation path exists" is no longer accurate either.
   Enclave attestation machinery is in-tree: `creek/config.py` carries
   `enclave_url`, `enclave_expected_measurement` and
   `enclave_attestation_pubkey`, and `creek/classify/llm/providers.py` has
   `verify_enclave_attestation` with a nonce anti-replay check, an Ed25519
   signature check and fail-closed refusals. **But it attests an *egress* peer**
   — Creek verifying a model enclave before sending it prompts — **not an
   *ingress* consumer**, which is what Adepthood's Decision (b) needs. So the
   named capability is still structurally unreachable while its owning epic is
   closed. The open question is: does the existing attestation primitive get
   reused for consumer ingress, or does the contract drop attestation and
   ratify the flat refusal of question 1? Neither answer is Creek's alone to
   give.

3. **Client-supplied consumer identity.** `CREEK_MCP_CONSUMER` still exists as
   the local-stdio audit default, while remote MCP derives the consumer from
   the bearer's `client_id` and `/v1` does the same.
   [#1094](https://github.com/Geoffe-Ga/Creek-Vault/issues/1094)'s own
   acceptance item 4 asks for the client-side `CONSUMER_ID = "CREEK_MCP_CONSUMER"`
   constant in `backend/src/domain/creek_vault.py` to be **deleted** rather than
   corrected. **This repository cannot verify that deletion** — that file does
   not exist here, and a `backend/` directory does not either; what the
   truth-up could observe of the consumer side is recorded, with its method and
   its date, in [Scope of the 2026-08-21 truth-up](#scope-of-the-2026-08-21-truth-up-875--1094).
   Creek's side is described precisely under
   [Consumer identity & auth model](#consumer-identity--auth-model); the
   Adepthood side is theirs to change and theirs to confirm.

4. **Blank consumer `client_id` at the verifier boundary** —
   [#1100](https://github.com/Geoffe-Ga/Creek-Vault/issues/1100) is open. See
   the residual note under
   [Consumer identity & auth model](#consumer-identity--auth-model). The auth
   story is not being claimed as fully closed.

5. ~~**The handshake's `transport` field is a constant**~~ — **resolved by
   [#1583](https://github.com/Geoffe-Ga/Creek-Vault/issues/1583)**. The choice
   the question left open was between making the field live and deleting it as
   unfixable without a request context; it was made live, because the answer
   never needed a request context in the first place. The transport is a
   *process-lifetime* fact the operator chooses at start-up, so `build_server`
   can be told it once — which is what it now requires, with no default. The
   field is safe to read for what it says (the channel this server serves) and
   is still not the right input for "am I capped?"; see the note under
   [Handshake / capabilities](#handshake--capabilities--creekhandshake).

6. **Whether an `incompatible` capabilities response should probe the vault at
   all.** It does today, so `vault.available` is a real boolean at that status,
   and both capability-state tables now say so — that was
   [#1150](https://github.com/Geoffe-Ga/Creek-Vault/issues/1150)'s requested
   correction, and it is delivered and pinned. The residual question #1150
   raised in passing — whether the cheap version check should be reordered
   *ahead* of the vault probe, which would make the cell genuinely unspecified
   rather than merely undocumented — **outlives the issue**:
   [#1148](https://github.com/Geoffe-Ga/Creek-Vault/issues/1148) is closed and
   changed only the *audit* half. It is therefore recorded here, in a document
   consulted at every bump, rather than left on a closed issue — the same
   reasoning as the OpenAPI revisit trigger in the sibling ADR. The current
   behaviour and the argument for keeping the probe are in that ADR's state
   table and in `creek_mcp/httpapi/capabilities.py`.

7. ~~**Join key: colour or name?**~~ — **resolved: colour**, by the ruling of
   2026-08-21 in adepthood's
   [ADR 0004](https://github.com/Geoffe-Ga/adepthood/blob/main/docs/adr/0004-creek-vault-http-application-boundary.md)
   ("Colour is the primary key, not the name"). The F-code is what crosses the
   wire. Each side turns it into a colour with a map of its own: Creek's
   `FREQUENCY_COLORS` below, and Adepthood's `FREQUENCY_COLORS` in
   `backend/src/domain/frequencies.py`. Read side by side on 2026-12-30, the two
   agree on all ten. A name is for display and never a join key: Adepthood's
   names for F5 to F8 differ from Creek's. The
   *case* for colour is also in-repo: this repo's own frequency labels drifted from
   the canon once already
   ([`2026-05-23-frequency-naming.md`](./2026-05-23-frequency-naming.md),
   ONTOLOGY-001 — canonical names won and the drifted artefacts were
   re-pinned), so a name join can mismatch silently wherever two sides' labels
   differ, while a colour designation is a 1:1 map this repo machine-checks
   (`FREQUENCY_COLORS` in `creek-tools/creek/generate/indexes.py`, sourced from
   §6.1 of the ontology prompt — **the code-side source of truth for the colour
   designations**, which the prompt itself also publishes in prose in the
   colour column of §6.1 and again in §7.2, and which the repo's two derived
   maps track: `_ALTITUDE_COLORS` in `creek/generate/ontology_glossary.py` and
   `_FREQUENCY_TO_COLOR` in `creek/classify/weighted.py`, the latter pinned
   against `FREQUENCY_COLORS` by `tests/test_weighted.py`). Two limits kept
   this an open question, and neither does now:
   - **Colour is on neither side's wire.** No `/v1` response model and no
     schema under `docs/contracts/adepthood-v1/schemas/` publishes a colour
     field; `FREQUENCY_COLORS` is an internal map that renders vault indexes
     and classifier prompts. That is still true, and it is not needed: the
     F-code is on the wire, and it maps to one colour on each side.
   - **Only Creek's half of the map is knowable here.** Adepthood's half is
     recorded in adepthood, at the path above. Nothing in this repository
     re-checks it, so a change to either map has to be made in both.

### Scope of the 2026-08-21 truth-up (#875 / #1094)

[#1094](https://github.com/Geoffe-Ga/Creek-Vault/issues/1094) asks for four
things. **Only the first is performable in this repository**, and it is done
above. Acceptance items 2–4 change files that exist only in
`Geoffe-Ga/adepthood` — `docs/creek-vault-mcp-contract.md` and
`backend/src/domain/creek_vault.py`; neither path, nor a `backend/` directory
at all, exists here. **No pull request in this repository can close them**, so
#1094 is answered here only for its Creek half, and its consumer half is
reported below as an observation rather than as a Creek deliverable.

The three consumer-side items were checked on **2026-08-21** by reading
`Geoffe-Ga/adepthood` through the GitHub API — not from this working tree, and
not from any file this repository's tests can pin. Nothing in this repository
re-checks these rows; they can go stale the moment the consumer changes, and
the authority on each is the adepthood repository itself.

| #1094 item | Where it lives | Status (this repo's evidence) |
|---|---|---|
| 1. Update the Creek copy to the shipped surface | this document | **Done** — pinned by `tests/test_mcp_contract_adr_shipped_surface.py` |
| 2. Mark adepthood's Decisions (b)/(c) as blocked, not guaranteed | `adepthood` | **Done there.** Observed 2026-08-21 and again 2026-12-30: `docs/creek-vault-mcp-contract.md` now points at ADR 0004 Decision 6 and records the ciphertext/attested transit topology as "entirely unshipped", with journal entries and document uploads both skip-only |
| 3. Remove adepthood's "one vocabulary under three names" / "same shape as `WheelBalanceResponse`" | `adepthood`, and both ADRs here | **Settled the other way** (amended 2026-12-30). Observed 2026-08-21: that document's Wheel section called the shared cardinality "a numeric coincidence, **not a semantic identity**". The owner ruled the opposite that same day, and observed 2026-12-30 the section reads "**a semantic identity, not an accident of size**". Neither quoted phrase is in it. The split #1072 made still holds: Creek owns the count and share, Adepthood the projection |
| 4. Delete client-side `CONSUMER_ID = "CREEK_MCP_CONSUMER"` | `adepthood` | **Done there.** Observed 2026-08-21 and again 2026-12-30: `CONSUMER_ID` is absent from `backend/src/domain/creek_vault.py`, and adepthood's ADR 0004 records it as no longer existing in that codebase, resolved by `adepthood#2047` |

The consumer-side work landed under `adepthood#2044` (ADR 0004, which moved the
application boundary to HTTP/JSON) and the `/v1` cutover `adepthood#2047`,
which together retired that document's role as a mirror of this one. Note that
the boundary those issues ratify is the **`/v1` HTTP adapter**, described in the
[sibling ADR](./2026-07-31-adepthood-http-application-api.md); this document
remains the record for the MCP *agent* adapter, which Adepthood no longer
speaks.

Creek's side of item 3 was ruled here as a naming-layer hedge, not a semantic
identity. *(Amended 2026-12-30: that ruling is overturned. Both ADRs now record
the ten positions as one set, under [Ontology version](#ontology-version) and in
the sibling's [Wheel](./2026-07-31-adepthood-http-application-api.md#wheel)
section, and `tests/test_ontology_vocabulary_docs_drift.py` pins that. With it,
all four items of #1094 are settled.)*

## Change log

| Contract version | Date | Change |
|---|---|---|
| `0.50.0` | 2026-12-01 | **The voice pass is judged by a model (#2161, epic #2155).** Which passages a register keeps under `07-Voice/Register-Samples/`, and the metaphor families and rhetorical moves a voice profile lists, are now a model's judgment; the hand-weighted exemplar score (confidence, length band and classification-completeness bonuses times the audience multiplier), the keyword metaphor families and the regex rhetorical-move counts are deleted. Sentence, paragraph, transition, punctuation, recurring-phrase and citation measurements stay deterministic, and `voice_audience_weighting` now weights only the measured citation density. `POST /v1/voice-profiles` accepts the writer's relayed key (`X-Creek-Provider` / `X-Creek-Provider-Key`, ADR-0015): the key's route is asked first, then the vault's own `classification` routes under the model pin; each passage's own tier is asked of the router chokepoint before a prompt is built, so an INTIMATE passage never reaches a route that is not intimate-eligible (the collector's consent gate already keeps it out of the corpus). Every quotation a model returns is checked verbatim against the passage it cites. A pass no model could judge still writes each profile's measurements (frontmatter `judged: false`, tag `needs-judgment`) and prunes samples whose fragment left the corpus, chooses no new sample, and fails `inference_unavailable`; a failed call fails the job with no code; a refused key fails it `request_key_rejected`. The key rides to the worker in memory only. `VoiceProfilesResponse` is unchanged. MCP `creek.report` types `voice`, `lexicon` and `rhetorical-patterns` refuse with the judge's fixed reason when no model can judge (`voice` after writing its measurements), and `lexicon` now reads the vault config, so an unloadable one refuses it as `report unavailable: <TypeName>`. `0.49` stays served; a caller below `0.50` has the key headers ignored on this route, as before. |
| `0.51.0` | 2026-12-01 | **The owner can reset what the removed stand-ins wrote (#2163, epic #2155).** A sixteenth capability, `stand-in-reset`, publishes `POST /v1/stand-ins/reset` (`StandInResetRequest` with a required `dry_run`; `StandInResetResponse`: `status`, `dry_run` and one `{category, cleared, unverified}` per category — `classifications`, `praxis-pages`, `decisions`, `paradoxes`, `voice-lexicon`, `rhetorical-patterns`, `register-samples`, `cluster-names` — and nothing else). It runs the same body as `creek reset-stand-ins`: a `classification_method: rules` fragment is reset to `none` with its frequency, wavelength, voice, praxis and audience axes unclassified (body, `privacy_tier` and tags untouched); keyword praxis pages, keyword decisions, rule paradoxes and unstamped voice lexicon, rhetorical-pattern and register-sample notes are removed. Each is recognised by provenance the writer left on disk (`derived_by: model`, `detection_method`), and anything whose origin cannot be shown — an owner-edited note, a thread or eddy title — is only counted as `unverified`. The voice writers now stamp `derived_by: model`. The reset holds the content-mutation lock (`temporarily_unavailable` when another writer holds it) and answers only the vault's sole configured consumer (`privacy_refused` otherwise); nothing runs it automatically. `0.50` stays served; a caller below `0.51` is neither told about nor served the route. |
| `0.52.0` | 2026-12-02 | **A late journal write cannot outrun a later withdrawal (#2233).** `PUT /v1/journal-entries/{external_id}` accepts an optional per-entry `revision` in its body (a JSON integer, 1 to 2^53 - 1) and `DELETE` the same as its `revision` query parameter (`JournalWithdrawQuery`). A revisioned withdrawal records a durable, content-free tombstone per consumer and entry, first thing under the journal mutation lock, which outlives the purge; a revisioned write at or below that tombstone, or at or below the last revision applied, is refused under the same lock with the new `409 stale_revision` (terminal) and writes nothing. A withdrawal always erases, whatever its revision, and never lowers a tombstone. The handshake carries `journal_revisions: true`. A request with no revision is served exactly as before and is not held to a tombstone; a caller below `0.52` that sends a revision is refused `invalid_request` and is told about neither the flag nor the code. `0.51` stays served. |
| `0.53.0` | 2026-12-02 | **A content-free, separately chained access log the owner can copy off the vault (#2210, epic adepthood#3885).** A seventeenth capability, `access-log`, publishes `GET /v1/access-log?after=&limit=` (`AccessLogQuery`: `after` >= 0, default 0; `limit` default 100, clamped to 500; `AccessLogResponse`: `status`, `rows` in `seq` order and `head: {seq, hash}` of the whole log). Every MCP audit entry is now mirrored, in the same locked section, by one row of `00-Creek-Meta/audit/access.jsonl` holding exactly `seq` (contiguous from 1), `at` (UTC, whole seconds, `Z`), `consumer`, `tool`, `outcome` (`admitted`, `refused`, `accepted`, `completed`), `returns_content` (from a closed per-route and per-tool table) and `on_behalf_of`, plus `prev`, the SHA-256 of the previous row's canonical JSON (sorted keys, no whitespace, ASCII escapes; zeroes for the first). No argument, path, fragment id, title or content hash is in a row, so the hashes reveal nothing beyond the rows. A start-up verifier checks the chain and an anchor of the last head and logs problems by type and count only. The route answers only the vault's sole configured consumer (`privacy_refused` otherwise) and writes nothing. Every route that requires a minor reads an optional `X-Creek-On-Behalf-Of` header (`^[A-Za-z0-9_-]{1,128}$`, else `invalid_request` before dispatch) and records it on the request's rows, never interpreting it. `0.52` stays served; a caller below `0.53` is neither told about nor served the route and has the header ignored. |
| `0.55.0` | 2026-12-03 | **`eddies` and `threads` are durable, paced jobs on `/v1` (#2192, epic #2188), additive.** Until now both cluster stages ran on the request thread, unpaced, with no deadline (a write route): on a managed vault of about 13,000 fragments `threads` cost 150–170 CPU-seconds and `eddies` 16–21, enough to spend a `shared-cpu-1x` Machine's burst balance and throttle every other request (incident 2026-11-29, #2177). For a caller declaring `0.55`, `POST /v1/links` with `eddies` or `threads` answers `202` with a job handle, exactly as `embeddings` has since 0.14; the stage runs detached under the managed-vault `CpuPacer` (5% of one core), consulted per similarity block of the eddies clustering, per row of the threads pair scan and between member-rewrite batches, never while the content lock is held. It shares the one-active-pass-per-consumer admission (`503 unavailable`). `GET /v1/jobs/{job_id}` serves the `LinkResponse` the synchronous route returned, unchanged, with `kind: "link"` and the stage as `method`; a refusal ends the job `failed` with the `failure_code` an `embeddings` job uses (`inference_unavailable`, `busy`, `request_key_rejected`). No wire model, status or error code moves. A caller declaring `0.54` or earlier is served both stages synchronously with `200`, byte-identical; `0.54` stays served. |
| `0.56.0` | 2026-12-03 | **A `/v1` job cut off by a restart resumes when the vault next starts (#2203, epic #2188), additive.** Until now a classification, link or voice job whose process stopped mid-pass (a restart, an out-of-memory kill, a deploy or a Machine stop) stayed `running` on disk, and the first poll after the restart rewrote it `failed` with `failure_code: null`; the caller read that as a lost job and resubmitted a whole-corpus pass from zero although the work was resumable. Now the vault re-queues every such job as it starts, under its new worker, one active pass per consumer, in admission order, and runs it to a terminal state: classification skips the fragments it already stamped, the embeddings pass starts from its last checkpoint. A poll that arrives before the resume has re-queued the job reads `queued`, never `failed`. A request-scoped key is still never persisted (ADR-0015): a resumed job runs keyless, so one that needed the writer's key and has no other route ends `failed` with `inference_unavailable`. `JobFailureCode` gains `interrupted`: a job cut off again after its third resume is given up with it, so a pass that itself stops the process cannot loop forever; the work it finished is kept, so resubmit once, then tell the owner. A caller declaring `0.55` or earlier is served `failure_code: null` for that job; `0.55` stays served. |
| `0.57.0` | 2026-12-10 | **An upload can refuse to replace a different document under its id (#2308, consumer adepthood#3869), additive.** adepthood derives a loose file's `external_id` from the account and the bare filename, so two different `notes.md` files share one id, and the second silently replaced the first (`updated`, same `fragment_id`, the first text gone). `POST /v1/uploads` now takes an optional `if_exists` (`UploadIfExists`): `replace`, the default and the only behaviour before this minor, or `refuse`. With `refuse`, a single document whose id already holds different bytes — decided on the decoded bytes against those already staged for the id, before anything is staged and without running the ingestor, and counting a ledger record whose staged bytes are gone as different — is refused under the content-mutation lock with the new `409 document_exists` (terminal, a constant message naming neither the id nor the document), audited like any refusal, and the staged bytes, ledger, fragment and index are left byte-identical. A first upload still answers `created` and identical bytes `unchanged`. The check runs below the write-ceiling gate, the #970 overwrite gate and the one-id-one-extension rule, so it discloses nothing a caller not admitted to that id's content could not already learn. An export archive, a loose export `.json` and a Substack manifest never replace, so `if_exists` is accepted there and changes nothing. A request with no `if_exists` is served exactly as before at every minor; a caller below `0.57` that sends one (either value) is refused `invalid_request` and is never served the code. `0.56` stays served. |
| `0.62.0` | 2026-12-23 | **A draft's deletion can be confirmed, and voice jobs are listed (#1854, #2359), additive.** `DELETE /v1/voice-drafts/{external_id}` answered `privacy_refused` for a draft that was absent, the same as for one above the ceiling, so a caller whose acknowledgement was lost could never learn that the withdrawal had happened. For a caller declaring `0.62` an empty slot answers the delete's own body, `action: "deleted"`. Before either answer the draft's sidecar index row, cached embeddings and ledger rows are removed and read back as absent; a store that cannot be cleared or checked is `503 temporarily_unavailable`, and the same request finishes the work. An above-ceiling draft is still `privacy_refused` and untouched, so on this verb a caller can tell "above your ceiling" from "absent" for an id it already holds: the alternative is to say `deleted` about a draft that is still there. `GET` keeps the collapsed refusal. `GET /v1/pipeline/status` lists the caller's voice jobs in `jobs` (`kind` and `method` `"voice"`), which it left out because the published `kind` could not name one; for an earlier minor they are left out before the list is capped, so they never use up its rows. Recorded with this minor and changing no wire shape: a whole-vault purge erases job records, so polling a staged upload's job afterwards is answered as an unknown id, `503 unavailable`, where a one-document purge answers `failed` with `purged` (#2324); and `creek.upload` over MCP keeps waiting for a busy vault and then refusing, because an MCP call cannot be told later how a staged upload ended (#2325). No route, status or error code is added; `0.61` stays served. |
| `0.68.0` | 2026-12-30 | **Pipeline status names the folders only the command line fills, and the reset clears the old voice profiles (#2611, #2607, epics #2120 and #2155), additive.** `GET /v1/pipeline/status` gave `10-Liminal/Compost`, `10-Liminal/Compost/Review`, `10-Liminal/Compost/intimate-stubs` and `10-Liminal/Orphaned` a `writer` and no more, which reads as "filling", and on a managed vault none of them ever fills ([ADR-0020](../../creek-tools/docs/architecture/ADR/0020-orphan-tombing-stays-off-the-managed-surface.md), #2241). A `PipelineFolderStatus` row may now carry `command_line_only`, a closed reason: `no_remote_command`, `above_remote_ceiling` or `needs_whole_source`. The key is absent, never `null`, on every other row. `POST /v1/stand-ins/reset` gains the category `voice-profiles`, between `register-samples` and `cluster-names`: a `07-Voice/<register>-profile.md` the removed keyword report wrote is cleared, and one saved again since is counted `unverified` and kept. A caller below `0.68` is sent neither: its folder rows and its category list are the ones it always got, and its reset does not touch those profiles, since it could not be told of them. `0.67` stays in the window. |
| `0.69.0` | 2026-12-31 | **A purge says where an erased note is still named (#2631), additive.** The owner keeps past reports, so a scoped `creek.purge.*` call no longer changes a state, lint or review-queue report under `00-Creek-Meta`; it used to take out ids and links and leave titles. Its result gains `report_mentions`, a list of `{path, lines}`: each report's vault path and its line numbers (`14,32,40-52`), never the words, in a dry run too. `reports_unread` lists the reports it could not read in full. The owner looks at the lines, or redacts them, with `creek purge redact-report` on the vault's own machine; no MCP tool does that. No `/v1` route, wire model, status or error code moves. `DELETE /v1/journal-entries/{external_id}` still takes the entry's id and links out of those reports, because it confirms a withdrawal only once no page holds the id. `0.68` stays in the window. |
| `0.67.0` | 2026-12-27 | **A letter is read beside past notes and the caller's course (#2531, #2530, consumer adepthood#4180), additive.** `POST /v1/letters/{external_id}` read one entry and one margin note, so a letter could only encourage. `LetterRequest` now takes `course` (at most 80 pieces of `{frequency, phase?, title, text}`), `journal_external_id` and `care`. The vault places the entry on the wavelength, uses only the pieces about that place, and shows the writer at most three past notes by the rules of `0.63` ([ADR-0022](../../creek-tools/docs/architecture/ADR/0022-reflections-read-beside-past-notes.md)). `LetterResponse` may carry `past_notes`, each `{fragment_id, external_id}`, naming every note the letter was shown, so that a caller can remove the letter it keeps with one of its own pages. `care: true` asks for a careful letter, read beside nothing. Purging a fragment also erases the letters that were shown it, counted among the fragments affected. A caller below `0.67` that sends a new field is answered `invalid_request`; it is sent no `past_notes`, and its letters are read beside none. `0.66` stays in the window. |
| `0.66.0` | 2026-12-26 | **A vault says which tracked habits an entry says were done (#2392, consumer adepthood#4159), additive.** `POST /v1/completion-checks` (capability `completion-checks`) takes one entry of at most 50,000 characters, its tier, and up to 60 habits and practices the caller tracks, each `{index, name, kind, unit?}`. It answers `{status, hits, inference_source?}`: a hit names an index the caller sent and quotes the entry word for word, with `amount`, `unit` and `when` as the writer stated them, never converted or resolved. An invented index or quote is dropped. The model, its tier routing, the per-account cap and the writer's request key are a letter's, so an `intimate` entry reaches the vault's own model or is refused. No rule or keyword stands in for a model: with none, or an answer that cannot be read, the route is `503 temporarily_unavailable`. `status: "not_checked"` means the entry carried a care signal and no model was asked, which is not the same as `checked` with no hits. The vault reads no fragment for this and stores nothing from the request; the audit row holds only how many candidates there were. No error code is added. A caller below `0.66` is neither shown nor served it; `0.65` stays served. |
| `0.65.0` | 2026-12-25 | **A report that wrote nothing says why (#2430), additive.** `creek.report` answered `status: "ok"` and `report_paths: []` when no note qualified, while `creek report` printed the reason, so an agent told the owner that the report was made. The result now also carries `nothing_written`, the sentence the command line prints for that report type, present only when `report_paths` is empty. It is fixed text: no note, id, path or count. Every type but `tags` and `unnamed`, which always write a file, can carry it. A `decisions` answer that withheld notes speaks only of the notes the report could read. No `/v1` route, field, status or error code changes; `0.64` stays served. |
| `0.64.0` | 2026-12-24 | **An erased note leaves its pair notes too, and a remote pass is bounded (#2366, #1606, #1748), additive.** `creek.purge.*` results gain the integer `pair_notes_erased`: a paradox or synchronicity note holds both fragments' titles and a model's sentence about them, so erasing either fragment now erases the note, or keeps only what the owner wrote under its reflection prompt. `creek.classify` gains the integer `withheld_above_ceiling`: a fragment recorded above the caller's ceiling is not shown to an off-device model, is not judged by anything else, and waits for a pass that may; a local model is still shown it, and one with no recorded tier goes through. Its `errors` now holds one fixed sentence per file, because the engine's own text names files after note titles. On the network transport `creek.classify` and `creek.link` are refused while any whole-vault pass is running. **No `/v1` route, capability, wire model or error code moves** (the OpenAPI golden changes only `info.version` and the served minors); a `/v1/classifications` job is held to its declared ceiling the same way, so a job at `open` skips `personal` notes and reports `complete: false`. `0.63` stays served. |
| *(no contract change)* | 2026-12-24 | **A local server holds the `personal` cap by default.** A stdio caller is usually an AI assistant that sends what it reads to its own model provider, so `creek-tools-mcp` now refuses `intimate` and `all` over stdio before dispatch, with `LOCAL_CEILING_REFUSAL_REASON`, unless the vault's owner starts it with `--allow-intimate`. The stdio handshake's `tier_model.ceilings` follows the setting. **No minor.** A network consumer, which is what Adepthood is, sees nothing move: same cap, same reason, same handshake. No tool, field, status or error code is added, removed or renamed. |
| `0.63.0` | 2026-12-23 | **A reflection names the past notes it draws on (#2288), additive.** A reflection is read beside at most three of the owner's own past notes, found by frequency, phase and dosage ([ADR-0022](../../creek-tools/docs/architecture/ADR/0022-reflections-read-beside-past-notes.md)). `ReflectionNote` may now carry `past_note` (`fragment_id`, `external_id`, `title`, `written_on`, `relation`, `quote`), its `quote` checked verbatim against the passage the model was sent; it is absent when a note draws on none. `external_id` is the caller's own journal id when the past note is an entry it upserted, by the `GET /v1/praxis` rule, and `null` otherwise. Each past note is looked up again before the answer is sent, and one deleted or raised above the ceiling meanwhile is left out. `ReflectionResponse` may carry `past_notes_unavailable: true` when the fragment index could not answer, so a client can tell "nothing fits" from "not looked up". `ReflectionRequest` takes an optional `journal_external_id` beside `content`: the id the caller wrote the entry under. The vault then does not read the entry beside itself, uses the labels it saved for it instead of a model call, and holds past notes to its privacy level. It resolves only inside the caller's own journal namespace, and an id that names nothing is answered exactly like an entry above the ceiling: ignored. A caller below `0.63` that sends the id is `invalid_request` and is sent neither response field. Two wire models join the bundle (`PastNoteReference`, `PastNoteRelation` nested in it); no route, status or error code is added, and `0.62` stays in the window. |
| `0.61.0` | 2026-12-22 | **A classification pass says when it used two routes (#1921), additive.** `inference_source` names one route for the whole pass, but a stage that may not see `intimate` content — the pool, a cloud key, a writer's key — has its `intimate` fragments sent to the vault's own model, so a pass over mixed tiers used two routes and named one. `ClassificationResponse`, read inside `JobStatusResponse.result`, gains `split_route`: `true` when any fragment went to a route other than the one `inference_source` names, `false` when none did. It records what was dialled, not what is configured, and a call that was made and failed counts. The label still only ever over-states what left: no pass that reached the pool says `local`. `true` also tells the caller the vault holds `intimate` content, as `intimate_skipped` on `LinkResponse` has since `0.46`, and nothing else about it. The MCP tool `creek.classify` returns the same key. The key is omitted for a caller declaring `0.60` or earlier, whose body is byte-identical, and for a job recorded before this minor. No route, status or error code moves; `0.60` stays served. |
| `0.60.0` | 2026-12-22 | **Two MCP results and the handshake stop overstating (#1511, #1923), additive.** `creek.report` with `report_type="decisions"` answered `report_paths: []` both when there was nothing to report and when the unconditional intimate screen had refused fragments. It now also carries `withheld`, the number refused, and `notice`, the sentence the CLI prints, present only when that is not zero. Both are counts only — never an id, a title or a path — and structurally zero below `ceiling=intimate`, because the ceiling is applied before that screen. `creek.reflect` gains `grounding_dropped`, present only when retrieved snippets were dropped to fit the prompt cap; on both surfaces a dropped neighbour no longer selects a `related_praxis`, `related_eddies` or `related_threads` entry, so "related" cannot name something the prompt never carried. `GET /v1/capabilities` serves `inference_pool: true` only when the vault's own `generation` stage resolves to the pinned pool, which is what its published description says; a vault with a pool pinned but another route used to serve `true` and then answer with a different `inference_source`. **No `/v1` route, wire field, status or error code moves**, and `0.59` stays served. |
| `0.59.0` | 2026-12-11 | **An upload that meets a busy vault is staged, not refused (#2129), additive.** An upload arriving while a classify or link pass held the content-mutation lock waited 10 seconds and was refused `503 temporarily_unavailable` (with `Retry-After` since 0.31), so a folder import stalled for the length of a pass. `POST /v1/uploads` now tries the lock without waiting and, when it is held, answers `202` with `UploadStagedResponse` (`status: "staged"`, `tier_ceiling`, `external_id`, `job_id`); the `202` body is published as `UploadAcceptedResponse`, the `manifest` and `staged` bodies told apart by `status`. The upload is ingested when the lock frees, by one drain per process running the code path a synchronous upload takes. Gates decided before the lock (shape, tier ceiling, size caps) are still answered at once and nothing they refuse is staged; gates decided under it (#970 overwrite, one-id-one-extension, `if_exists: refuse`, format) run when the upload does. `GET /v1/jobs/{job_id}` serves the outcome: `result` is the `UploadResponse` or `UploadManifestResponse` the route would have answered, and a refusal ends the job `failed` with a new `JobFailureCode` — `privacy_refused`, `document_exists`, `unsupported_source`, `invalid_request` or `purged` (the document was erased before the upload ran; a purge erases its queued copies too) — or `null` for a server fault. Uploads of one `external_id` land in the order they were sent: a write of an id whose earlier upload is still staged is staged behind it (below 0.59, and on `creek.upload`, refused `503 temporarily_unavailable`), and a `POST /v1/upload-bundles` member with such an id is `deferred`. At most 100 uploads and 100 MiB wait at once; past either cap the upload is answered `503 temporarily_unavailable` as before. An upload job is outside the one-active-job-per-consumer rule. A staged upload cut off by a restart is re-queued when the vault starts, as every `/v1` job is since 0.56, and staged bytes no job owns are removed. `0.58` stays served and a caller declaring it is answered exactly as before. |
| `0.58.0` | 2026-12-10 | **A folder of loose documents goes up as one request (#2309, consumer adepthood#3869), additive.** Seeding a folder cost one `POST /v1/uploads` per file. An eighteenth capability, `upload-bundle`, publishes `POST /v1/upload-bundles` (`UploadBundleRequest`: a base64 ZIP under the upload's 10 MiB decoded cap, a required `tier`, an optional `timestamp` and 1 to 500 `members` of `{path, external_id}`, no path or id repeated; `UploadBundleResponse`: `status`, `tier_ceiling` and one `UploadBundleMemberResult` `{path, external_id, outcome, fragment_id?, affected_fragment_ids?, code?}` per member in declared order, `outcome` an `UploadBundleOutcome`: `created`, `updated`, `unchanged`, `refused`, `deferred`). The ZIP's file entries must be exactly the declared paths, else `422 invalid_request` with nothing written, as is an unreadable or unsafe ZIP or a repeated entry name. Each member runs the code path a lone `POST /v1/uploads` of `{filename: basename(path), external_id, tier}` takes — same gates, staged path, ledger, receipt and audit entry — so a re-sent member answers `unchanged`, and a member and a lone upload of the same id and bytes are one fragment. A member that would leave the single-document path (an export archive, a loose export `.json`, a Substack manifest or subscriber list) or that a lone upload would refuse (an unsupported extension, a member over 10 MiB, the #970 or one-id-one-extension gate) is `refused` with that `code` alone; the others proceed. Members run in order under one content-mutation lock hold (busy: `503 temporarily_unavailable`, nothing written) and a 45-second soft budget read between members; members not started when it is spent are `deferred`, nothing of them written, so the caller re-sends just those. The ZIP is unpacked into a per-request scratch directory that is always removed and is never ingested as a directory, so nothing outside the members is tombed. `if_exists` is not accepted on a bundle. A whole-bundle tier refusal is audited once per declared member. The request body is capped at the upload's cap plus a per-member envelope (about 14.2 MiB). `0.57` stays served; a caller below `0.58` is neither told about nor served the route. |
| `0.54.0` | 2026-12-02 | **Operator grants: the one sanctioned way an operator reads a vault, logged as such (#2213, epic adepthood#3885).** An agent access token whose `client_id` is `operator-grant:<id>` (`[A-Za-z0-9_-]{1,64}`) is accepted only with a `reason` claim from a closed set (`owner_requested_support`, `security_incident`, `owner_data_recovery`), a lifetime `exp - iat` of at most 24 hours, a `scope` of exactly `vault:read` (the read profile: no write, desk, journal, pipeline or purge tool), and a revocation check configured on the vault so the owner can end it; any shortfall is refused like any bad token, and no static consumer may be configured under the prefix. `/v1` takes no agent token, so a grant cannot export or reach any `/v1` route. Every call under a grant, admitted or refused, is audited under its `client_id`, and its `GET /v1/access-log` rows carry `operator_reason` (`AccessLogOperatorReason`), a key present only on such rows and part of their hashed line; every other row is byte-identical to `0.53`. `0.53` stays served. |
| `0.49.0` | 2026-11-30 | **Praxis on `/v1`: `praxis` (#2184).** The practices the owner's writing has surfaced in `04-Praxis` reached adepthood only as the three `related_praxis` on a reflection; the Corpus page could show a count and nothing to open. A fifteenth capability, `praxis`, publishes `GET /v1/praxis` (`PraxisListResponse`: `pages` — at most 100, by cadence `Daily`, `Seasonal`, `Situational`, then title — and `keyword_derived`) and `GET /v1/praxis/{praxis_id}` (`PraxisPageResponse`: `page` plus the body as `markdown`). Each `PraxisSummary` carries `praxis_id` (the page's frontmatter id, `praxis-<fragment id>` for a written page), `cadence`, `praxis_type`, `status`, `title`, `excerpt`, `sources: [{fragment_id, title, external_id}]` and `derivation: {potential, cadence}` (`model` | `keyword`). Both routes adapt `creek_mcp/praxis_pages.py`, the admission MCP `creek.praxis.read` (#2183) uses: a page is served only when its own `privacy_tier` stamp (missing ranks intimate) and every `derived_from` fragment resolve and are within the request's ceiling header. A missing, ambiguous, opaque or above-ceiling id is the same `privacy_refused`; the listing omits what is not admitted. `external_id` is set only for a source that is a journal entry this caller upserted, `null` otherwise. `derivation.potential` is `model` only on the writer's `derived_by: model` stamp (every page written since #2183); pages written before read `keyword` until the #2163 reset. The audit records `has_id` only. `0.48` stays served; a caller below `0.49` is neither told about nor served the routes. |
| *(no contract change)* | 2026-10-27 | **Documentation: `/mcp` on managed vaults truthed up after #1974.** The paragraph that said provisioning does not yet write `CREEK_MCP_RESOURCE_URL` / `CREEK_MCP_AUTHORIZATION_SERVER` now records what #1983 shipped: per-activation settings written by the control plane given `--oauth-authorization-server`, and `--roll-mcp-oauth` for allocations provisioned earlier. No tool, shape or version moves. |
| *(no contract change)* | 2026-10-24 | **Documentation: the agent surface of epic #1961 is recorded (#1969).** Adds [Agents over `/mcp`](#agents-over-mcp-epic-1961) — `/mcp` inside every `/v1` process and behind the Fly edge (#1962), the RFC 9728 metadata, `401`/`403` challenges and JWT acceptance rules (#1963), the four grant names and their tool sets (#1964), `creek.jobs.read` and the `accepted` long-call envelope (#1966) and the per-person attribution limit (#1976) — adds the OAuth row to [Consumer identity & auth model](#consumer-identity--auth-model), corrects the `network` transport row (an issuer alone now satisfies its auth requirement), and moves this document's two "every minor up to …" notes from `0.18.0` to `0.22.0`. **No minor moved here, and none moved for #1962–#1967 either**: they changed the agent adapter's surface — a new tool (`creek.jobs.read`), a new `status` value and two new keys on `creek.draft`, a grant-filtered `tools/list`, two new handshake keys (`auth`, #1963; `request_key_providers`, #1967), the BYOK headers and `inference_source` on the three model-calling tools (#1967) — while `0.21` was current, and `0.22.0` (#1968) was cut after all of them, so every `0.22` server carries them and a `0.21` server may already. This row records that fact rather than a new contract event. `creek.jobs.read` has been in the shipped-surface test's `NON_ADEPTHOOD_TOOLS` since #1966: it is an agent tool, not one Adepthood's backend calls. |
| `0.48.0` | 2026-11-30 | **The keyword classifier is deleted everywhere (#2157, epic #2155), breaking for one MCP argument.** `/v1` has been model-only since 0.42; this removes what was left. MCP `creek.classify` defaults `method` to `llm` and accepts only `llm`: `method="rules"` is refused `unknown method 'rules'; supported: llm` with nothing written or audited, where it used to run the keyword `RuleClassifier`. `creek.classify.entry` still reports a legacy `classification_method: rules` a vault classified before this change may carry, until the owner-triggered reset (#2163); nothing writes it any more. Outside the wire: `creek classify --method` accepts only `llm`, `creek process --no-llm` and `creek fill --upgrade` are gone, `creek process` with no reachable model writes its fragments tiered and unclassified and exits 1, Tier A of `creek sync` no longer classifies, re-atomization recurses on the model's verdict (children classified by the model or left unclassified; `classification.confidence_threshold` and `reatomize_threshold` deleted), and the ontology specialist reads the model's verdict on disk instead of re-classifying by keyword. No `/v1` route, wire model, status or error code moves; `0.47` stays served, and a `0.47` MCP caller that names `rules` is refused the same way. |
| `0.47.0` | 2026-11-30 | **Every link stage writes a model-backed result or refuses (#2159, epic #2155), breaking.** The `temporal` stage is deleted: it scored pairs inside a time window by a hand-weighted label score and returned a count, writing nothing, while dashboards read the count as work done. `LinkMethod` loses `temporal`, so a `POST /v1/links` body naming it is refused `422 invalid_request` at every served minor — the one change in the window that is not byte-identical for an older minor, taken on purpose as #2156 took `rules` — and `PipelineStage` loses `linked:temporal`: `GET /v1/pipeline/status` holds six stages, and a stage-log line an older server wrote for it is skipped on read. Threads join on embedding similarity only: the frequency-label agreement gate, the frequency-only mode a vault with no vectors fell back to, and the `thread_union_without_embeddings` config key are deleted, and a `threads` pass with no vector at all is `503 inference_unavailable`. Eddy and thread pages are named by a model from member excerpts (the `classification` route; on `/v1` the writer's relayed key first, from 0.46), each member's tier asked of the router chokepoint before a prompt is built, so an INTIMATE member never reaches a provider that is not intimate-eligible; the TF-IDF title scoring is deleted. A cluster no model could name keeps a structural placeholder (dominant source plus date span), tagged `needs-name`, with its membership written; a later pass with a model names it and moves its members' links. An existing named page keeps its title and is not re-asked. The count is the new optional `LinkResponse.names_pending` (and `creek.link`'s `names_pending`), and a non-zero count records the stage `partial`. A caller declaring `0.46` or earlier is served the body without `names_pending`; `0.46` stays served. |
| `0.46.0` | 2026-11-30 | **`POST /v1/links` accepts the writer's relayed provider key (#2154, epic #2155).** Owner decision 2026-11-25: link by meaning on the writer's own key until the attested pool (#1896, #1899, #1875) is live. The embedding stages (`embeddings`, `eddies`, `threads`) resolve their route in order: the attested pool; then the relayed key's vendor embeddings API — OpenAI's `text-embedding-3-small`, the only one of the two request-key vendors that publishes one; else the fixed `embedding model unavailable` refusal, published `inference_unavailable` (0.41). No local fallback is invented and the operator's key is never spent. The key rides `X-Creek-Provider` / `X-Creek-Provider-Key` (ADR-0015), is held in memory for the request or the job's worker only, and is never logged, persisted, audited or echoed. Each fragment's own tier is asked of the router's chokepoint before any request is built: OPEN and PERSONAL titles are sent, INTIMATE ones never are; they are skipped and counted in the new optional `LinkResponse.intimate_skipped` (also set by the pool route, `0` on the local route and for `temporal`). A key its vendor refuses (`401`/`403`) is `424 request_key_rejected` on a synchronous stage — `createLink` now documents `424` — and `failure_code: "request_key_rejected"` on an `embeddings` job. Cache rows are tagged route `request_key:openai` plus the model id, so a later move to the pool re-embeds rather than mixing vector spaces; no similarity threshold is pinned for that model, so the vault config's applies. `CapabilitiesResponse` gains `embedding_request_key_providers` (`["openai"]` on a managed vault, `[]` otherwise). `creek.link`'s MCP result gains the same `intimate_skipped` count. A caller declaring `0.45` or earlier has the headers ignored on this route and is served neither new field, byte-identical; `0.45` stays served. |
| `0.45.0` | 2026-11-30 | **A `/v1` voice pass: `voice-profiles` (#2153).** A managed vault has no operator shell, so its `07-Voice/` stayed empty: the voice report was reachable only from `creek report --type voice` and the MCP `report` tool. A fourteenth capability, `voice-profiles`, publishes `POST /v1/voice-profiles`: no body, `202` with a durable job handle, and a job that runs the same two halves the CLI runs (one shared body, `creek.generate.voice.run_voice_pass`) — per-register profiles under `07-Voice/` and ranked register samples under `07-Voice/Register-Samples/`, deleting the copies whose fragment left the corpus. It runs at the caller's ceiling with the collector's intimate consent gate on, so an `intimate` fragment never becomes a sample; the other-authors path exclusion and the sample filename guard are unchanged. `GET /v1/jobs/{job_id}` serves its result as the new counts-only `VoiceProfilesResponse` (`tier_ceiling`, `profiles`, `samples_written`, `samples_removed`): no path, register name, fragment id or sample text. It shares the one-active-job-per-consumer admission (`503 unavailable`) and the content-mutation lock (`failure_code: "busy"`) with classification and linking. The pass calls no model yet, so the route publishes no request-key headers; exemplar ranking and the profiles' metaphor and rhetoric sections are still the keyword heuristics epic #2155 retires in #2161, which will take the writer's key here. A voice job is not a `GET /v1/pipeline/status` row: `PipelineJobSummary`'s closed `kind` cannot name it. `0.44` stays served; a caller below `0.45` is neither told about nor served the route. |
| `0.44.0` | 2026-11-30 | **The model, not keywords, decides a praxis page's type and folder (#2186, epic #2155).** The `04-Praxis` post-pass typed each page from a keyword map over the source body ("daily"/"habit"/"morning" → `habit`, `Daily/`; "commit"/"vow" → `commitment`, `Seasonal/`; else `insight`, `Situational/`), so "I committed a fix this morning" filed as a Daily habit. The classification answer's `praxis` section now carries `type` (`habit` \| `commitment` \| `insight`), recorded on the fragment as `praxis_type`, and the page is typed and filed from it alone; the keyword map is deleted. An `explicit` fragment the model gave no type gets no page and one pass error, so `ClassificationResponse.complete` is `false` and the `praxis_scanned` stage reads `partial` until a later pass gets a type. No route, wire field, status or error code moves; `0.43` stays served. |
| `0.43.0` | 2026-11-30 | **Praxis potential is the model's verdict or nothing (#2158, epic #2155).** A keyword signal table (a task checkbox, a `Decision:` label, two first-person commitments) ran after the model on every classify pass and could stamp `praxis_potential: explicit` on its own, which then wrote a `04-Praxis` page. It is deleted: a fragment is `explicit` only when the model's `praxis` answer says so. `praxis_marked` on `ClassificationResponse` (and `creek.classify`) counts the model's raises only, measured from the fragment as loaded; it used to count only what the keyword table added. The `praxis_scanned` stage on `GET /v1/pipeline/status` names the same model verdict plus the page post-pass (description change only). The vault-side `audience` axis is the model's `voice.audience` answer and stays unset without a model; it is not on the wire. No route, wire field, status or error code moves; `0.42` stays served. |
| `0.42.0` | 2026-11-30 | **Classification is model-only; `rules` is gone from `/v1` (#2156, epic #2155), breaking.** The owner's decision: "I'd rather fail than pass on keywords and rules." Three paths passed on keywords: an `llm` pass let the rule classifier's confidence (≥ `classification.confidence_threshold`) skip the model; a failed model call wrote the rules verdict stamped `rules`; and a managed vault answered a keyless `llm` job with a whole `rules` pass and reported success. Now every eligible fragment goes to the model, which is handed the fragment as loaded rather than a rules verdict; a failed call writes no verdict (the fragment keeps its previous classification, `complete` is false, and only the tier and hashtags may still be written); and a job with no model fails `failure_code: "inference_unavailable"` (0.41). The escalate-only privacy-tier pass is not a model judgment and still runs, on a refused pass too. `ClassificationMethod` loses `rules`, `ClassificationRequest.method` loses its `rules` default and is required, and `POST /v1/classifications`' only success is `202`. A body naming `rules`, or naming no method, is refused `422 invalid_request` at **every** served minor, nothing is written, and no keyword pass is run in its place — the one response in the window that is not byte-identical for an older minor, taken by refusing the retired request rather than narrowing the window. `creek.classify`'s MCP result loses `skipped_high_confidence`, and its `llm_call_failed` is no longer a subset of `classified`; the MCP tool's own `rules` method is #2157's to remove. `0.41` stays served. |
| `0.41.0` | 2026-11-30 | **A pipeline pass that no inference route can run says so: `inference_unavailable` (#2152).** `_failure_code` published only `request_key_rejected` and `busy`, and left an unloadable embedding model or an unreachable LLM provider codeless because no resubmit clears them (#1877). Codeless was indistinguishable from an unknown transient fault, so adepthood told the owner it would try again on its next pass, which no retry can make true. On every managed vault today the embedding stages meet exactly this: the image carries no `embeddings` extra and the pool is not live. The closed `JobFailureCode` gains `inference_unavailable`, served on `GET /v1/jobs/{job_id}` and on the `jobs` rows of `GET /v1/pipeline/status`. It is produced by exact equality on two fixed reasons and nothing else: `creek.link`'s `embedding model unavailable` and `creek.classify`'s `LLM provider unavailable for classification` (an `llm` pass with no reachable provider and no fallback). No vendor or engine text is ever matched. `ErrorCode` gains the same spelling for the synchronous `POST /v1/links` stages (`eddies`, `threads`), which answered the same condition `503 unavailable`: HTTP `503`, `retry_after_operator_action`, the fixed message `this vault has no model available to run this request`, no `Retry-After`. **The code is final for this vault until its operator adds a model or a pool. Do not resubmit; say the vault cannot do this yet.** It stays content-free: the model name, cache path and loader error remain on the tools' operator log records. This narrows #1877's rule rather than reversing it: a code is published when it changes what the caller should do or say, and every other operator-side fault (a vault config that cannot load) stays `null`. Both vocabularies are served from `INFERENCE_UNAVAILABLE_SINCE_MINOR` (`0.41`): a caller declaring `0.26`–`0.40` is served `failure_code: null` for the same job, and one declaring `0.40` or earlier is served `503 unavailable` on the link route, each byte-identical to what its minor published. `ErrorEnvelope`, `JobStatusResponse`, `PipelineJobSummary`, `PipelineStatusResponse` and `retry-policy.json` move; no route, request or success body does. `0.40` stays served, and the OpenAPI golden advances deliberately. |
| `0.40.0` | 2026-11-29 | **`POST /v1/classifications` can be scoped to the caller's own journal entries (#2182).** `ClassificationRequest` gains the optional `journal_external_ids`: 1 to 100 (`MAX_SCOPED_JOURNAL_IDS`) ids a `PUT /v1/journal-entries/{external_id}` could have been made under, the same admissibility rule (`addressable_journal_id`). They resolve only inside the caller's own journal namespace (the unscoped pre-0.16 location too when one consumer is configured, the rule withdrawal applies), through the journal ledger, and the pass visits only those fragments, each looked up through the id index under the content lock: nothing else under `01-Fragments` is listed or parsed. Before it, a consumer wanting the one entry its writer just finished classified paid for a whole-corpus walk under the content lock, which on a ~13k-fragment managed vault blocked an upload (incident 2026-11-29). An id that resolves to nothing is skipped silently and the response stays counts only, so this is not the fragment selector the 0.10 row ruled out: the caller can address nothing it did not write. A scoped pass appends no `classified` / `praxis_scanned` stage-log line, so `GET /v1/pipeline/status` never reads it as having covered the uploads; an `llm` one persists its resolved fragment ids on the durable job record. A caller declaring an earlier minor that sends the field is refused `invalid_request` (`CLASSIFICATION_SCOPE_SINCE_MINOR`). No route, response model, status or error code moves; `0.39` stays served. |
| `0.39.0` | 2026-11-26 | **MCP-only: every essay writing path reports its end-state voice rating.** 0.38 rated `creek.revoice`; `creek.draft`, `creek.author` and `creek.mission` `ok` responses now gain `voice_rating` (`in_voice`, `voice_distance`, `voice_distance_upper`, `diverging`, `signature_gaps`; `null` without a usable fingerprint), as do detached draft and author job results, and saved drafts and missions carry it in frontmatter. Off-voice is reported and logged to `00-Creek-Meta/voice-ratings.jsonl`, never refused; owner-voiced letters are rated into the ledger with no wire change. `creek.draft` also runs the voice-fidelity guard over MCP as `creek draft` does: it was never handed the owner's fingerprint, so `voice_guard_status` read `skipped:disabled` whatever the vault configured. No `/v1` route, wire model or capability moves; `0.38` stays served. |
| `0.38.0` | 2026-11-26 | **MCP-only: `creek.revoice` is judged on its end state, not on changed words.** The 0.30 gate counted new words, rebuilt sentences and a changed opening, so it refused a light touch on a passage that already read as the owner and could not tell a heavy rewrite into generic prose from a voice. Each rewrite is now rated against the vault's voice fingerprint (`voice_distance` against `ai_style.voice_distance_upper`) and checked for fidelity. An off-voice rewrite gets the one bounded retry and the better-rated attempt is **returned, not refused**; `voice_check.voice_applied` is the rating's `in_voice`, and the new `voice_check.voice_rating` carries `in_voice`, `voice_distance`, `voice_distance_upper`, `diverging` and `signature_gaps` (closed feature keys; both `null` without a usable fingerprint). `voice_check` loses `rewritten_ratio`, `copied_sentence_ratio`, `opening_similarity`, `unchanged_sections`, `style_distance_source` and `style_distance_output`; the reason `insufficient_transformation` is retired, while `no_owner_voice` and `fidelity_violation` remain. Every rating is appended to the vault's content-free `00-Creek-Meta/voice-ratings.jsonl` for monitoring. No `/v1` route, wire model or capability moves; `0.37` stays served. |
| `0.37.0` | 2026-11-25 | **`GET /v1/pipeline/status` counts the whole corpus per stage (#2147).** The `documents` list is clamped to the newest 200 uploads, so a consumer could count stages over one page only and a corpus of a few thousand files had no honest "x of y". `PipelineStatusResponse` gains `totals`: `documents` (every upload document of the caller, one per `external_id`, every tier) and `stages`, one `{stage, covered, partial, failed}` row per `PipelineStage` in pipeline order, listed even at zero so a stage is never inferred from absence. The three counts are disjoint and follow the outcome the document's own `stages` row carries (`covered` is `ok`); both are built by one function (`creek_mcp/pipeline_status.py`, `_stages`), so they cannot disagree, `totals.stages[ingested].covered` equals `totals.documents`, and what is left of `documents` after the three counts is what the stage has not run over. Totals ignore `limit` and the tier ceiling — a count names nothing, the rule `folders[].count` already follows — and add no filename, id or path. They are read from the upload receipts and the stage log alone: no fragment is resolved or opened for a document that is only counted, and `PIPELINE_STATUS_MAX_LIMIT` is unchanged. The field is sent to a caller declaring `0.37` (`PIPELINE_TOTALS_SINCE_MINOR`); one declaring `0.34`–`0.36` is served the body its minor published, byte for byte, and the totals are not computed for it. New wire models `PipelineTotals` and `PipelineStageTotal` join `CONTRACT_MODELS`; no route, status, error code or `retry-policy.json` entry moves; `0.36` stays served, and the OpenAPI golden advances deliberately. |
| `0.36.0` | 2026-11-20 | **Reflections and letters name the threads, eddies and praxis the entry touches (#2127).** `ReflectionResponse` gains the optional `related_threads` (at most 2 `{id, title, status}`, `status` one of `active` \| `dormant` \| `resolved`, enum `ThreadLifecycle`, read from the page's `02-Threads/` subfolder) beside the 0.9 `related_praxis` / `related_eddies`, and `creek.reflect` results gain the same key. `LetterResponse` gains all three. A thread is selected and admitted exactly as an eddy is (`creek_mcp/compiled_pages.py`): a page is named only when one of the entry's seed fragments links to it, the members on disk account for its `fragment_count`, and every member is within the caller's ceiling — never padded with an untouched page. A letter's seeds are the reflection's own: the corpus fragments nearest its source entry, retrieved at the caller's ceiling (`creek_mcp.tools.reflect.related_for_content`), looked up for a `created` or `unchanged` letter only, never on a refusal or escalation, and degrading to nothing on failure. No page body crosses the wire and the letter prompt is unchanged. Every key is omitted when nothing qualifies and for a caller declaring `0.35` or earlier (`RELATED_SURFACES_SINCE_MINOR`). New wire model `RelatedThread`. No route, status or error code moves; `0.35` stays served. |
| `0.35.0` | 2026-11-20 | **Letters and reflections write in the owner's own voice, and say so (#2126).** Every letter and reflection used one fixed "Higher Self" persona. `POST /v1/letters/{external_id}` and `POST /v1/reflections` (and `creek.reflect`) now build their style from the Writing Desk voice stack (`creek/author/reply_voice.py`): owner-authored, source-free style skills (voice-core and the `conversational` register, through `creek.author.voice.owner_style_sections`, the rule revoice's `owner_style_skills` uses), the owner's register samples admitted at the declared ceiling as a numeric profile with no sample words, and the persisted voice fingerprint when the ceiling admits `personal` and it is not thin. Canonical signatures, `11-Other-Authors` material and earlier AI letters (Voice Drafts: AI authorship, zero voice weight) never count; reflections are never stored. The care policy stays first and the Higher Self framing is kept, with "in the owner's own style, as described below" and the style block added; with no owner evidence both prompts are unchanged, and a missing voice is never a refusal. A reflection gives up the style, after its grounding and before refusing the entry, when the prompt would exceed the pool cap. `LetterResponse` and `ReflectionResponse` gain the optional `voice` (`owner` \| `higher_self`, enum `ReplyVoice`), served to callers declaring `0.35` or later and omitted below; a caller below `0.35` cannot read it, so its prompt also keeps the generic Higher Self voice, byte for byte, and its letters are stored `higher_self`. `creek.reflect` (no declared minor) always applies the owner style and always carries `voice`. A vault-written letter records its voice in its Voice Draft, so an `unchanged` repeat reports it and a letter stored before `0.35` reads `higher_self`. `creek fill` now runs `report/fingerprint`. No route, status or error code moves; `0.34` stays served. |
| `0.34.0` | 2026-11-20 | **What Creek did with each upload: `GET /v1/pipeline/status` (#2124, epic #2120, adepthood#3775).** A read on the existing `pipeline` capability, served only to a caller declaring `0.34` or later (the route's own `since_minor`; an earlier minor is refused `409 incompatible_version`, so a client that vendored an earlier contract never meets it). It returns `folders` — every folder `creek init` scaffolds outside `00-Creek-Meta`, empty ones included, each with `count` (every tier: a number names nothing), `last_written_at`, and either `writer` (the subsystem that fills it) or `writer: null` with a closed `writer_reason` (`container`, `owner_curated`, `indexed_at_parent`, `template_example`), so an empty folder that is filling and one that never will are told apart; `documents` — the caller's own most recent uploads (`limit`, default 50, clamped to 200), each with `external_id`, `filename`, `fragment_path`, `fragment_count` and a `stages` trail (`ingested`, then `classified`, `praxis_scanned`, `linked:<method>`, each `ok` / `partial` / `failed` with its instant); `documents_withheld`, the count of requested documents with any fragment above the caller's ceiling, which are never named; and `jobs`, the caller's ten newest durable pipeline jobs, read without recovering them. Stage rows come from two new append-only records, never inferred: upload receipts beside the ingest ledger (`State/ingest/upload-receipts.jsonl`, erased with the fragment by the ledger's own erasure pass) and a stage log the classify and link tools append (`State/stage-log.jsonl`); a whole-vault pass covers a document when it started at or after the document landed. No body or title crosses, and the read writes nothing. Six models join the bundle (`PipelineStatusQuery`, `PipelineStatusResponse`, `PipelineFolderStatus`, `PipelineDocumentStatus`, `PipelineStageRecord`, `PipelineJobSummary`), with two examples under `pipeline-status/`. No other route, body, status, error code or MCP tool shape moves; `0.33`, `0.32` and `0.31` stay served, and the OpenAPI golden advances deliberately. |
| `0.33.0` | 2026-11-20 | **A Substack export uploaded as loose files is identified file by file (#2123).** adepthood's folder import sends an unzipped export one `POST /v1/uploads` per file, and only a `.zip` had content-based source detection, so every `<post_id>.<slug>.html` post landed in `01-Fragments/Unsorted` as `platform: other` and `posts.csv` became a spreadsheet fragment. A `posts.csv` whose header carries Substack's `post_id`, `post_date` and `is_published` is now kept as the export manifest and writes no fragment: `creek.upload` returns `status: "manifest"` with `source_type: "substack"` and a `manifest_posts` count, and `POST /v1/uploads` answers it `202` with the new `UploadManifestResponse` to a caller declaring `0.33`. A `0.32` caller is served `415 unsupported_source` for the same file, a refusal its vocabulary already holds, and nothing is written. A `<post_id>.<slug>.html` upload carrying Substack's editor markup, or listed in a received manifest, routes to the Substack ingestor (`source_type: "substack"`, filed under `01-Fragments/Writing/Substack`) instead of `document`; a post-shaped name without that evidence stays a document. Manifest rows date and title posts uploaded afterwards and are joined only into a post declared at the manifest's tier or a more sensitive one. `POST /v1/uploads` documents a second success status; `UploadManifestResponse` joins `CONTRACT_MODELS`; no error code or `retry-policy.json` entry moves; `0.32` stays served, and the OpenAPI golden advances deliberately. |
| `0.32.0` | 2026-11-20 | **Classification fills `04-Praxis/`; `creek.purge.*` gains `praxis_pages_removed` (#2122).** `VaultWriter.write_praxis` had no caller, so the praxis pass stamped `praxis_potential: explicit` on fragments and no Praxis entity was ever written: `04-Praxis/` stayed empty in every vault and `related_praxis` (0.9.0) could never be non-empty. `creek.classify`, `POST /v1/classifications` (both `rules` and the `llm` job) and `creek process` now end with a post-pass, inside the content-mutation lock the pass already holds, that writes one `status: proposed` page per `explicit` fragment lacking one — `derived_from: [<fragment id>]`, titled with the fragment's first sentence, `praxis_type` from a keyword map (`habit` → `Daily/`, `commitment` → `Seasonal/`, else `insight` → `Situational/`) and stamped with the source's `privacy_tier` read fail-closed. Dedupe is by `derived_from` across all of `04-Praxis/`, so a re-run, or a page the owner moved or promoted, never yields a second page or a rewrite. Because such a page copies the fragment's words, a scoped purge now deletes a page whose **only** source is the purged fragment and reports it on the new integer `praxis_pages_removed` (a page with other sources keeps the id scrub); `_result_payload` forwards it, so — as at `0.6.0` — a `creek.purge.*` return shape moved and the minor moves. **No `/v1` route, capability or wire model moves** (the OpenAPI golden changes only `info.version`); `ClassificationResponse` is unchanged, and `0.31` stays served. |
| `0.31.0` | 2026-11-20 | **`temporarily_unavailable` says when to come back (#2121).** Every `503 temporarily_unavailable` served to a caller declaring `0.31` or later carries an advisory `Retry-After: 30` (integer delta-seconds), whichever layer refused: a route meeting the vault content-mutation lock, the concurrency shedder, or the request deadline. The case that earned it: a classify or link pass holds the content-mutation lock for its whole run, so an upload arriving meanwhile waits its 10 s bound and is refused; with no hint a bulk seeder guessed, gave up, and about one file in twenty landed. The value is the constant `TRANSIENT_RETRY_AFTER_SECONDS`, not a figure derived from the running pass (that would disclose how much work the vault holds, and no job records progress), and like `429`'s it is a hint outside `retry-policy.json`. The OpenAPI document declares the header on every route's `503`. `unavailable`, which shares `503`, gains no header: it needs an operator. A caller declaring `0.30` or earlier is served the response its minor published, byte-identical. No route, body, status, error code or MCP tool shape moves; `0.30` stays served, and the OpenAPI golden advances deliberately. |
| `0.30.0` | 2026-11-19 | **MCP-only: `creek.revoice` judges whether it applied the owner's voice.** A revoice of a 22 KB analytical essay returned `ok`. Its opening was nearly unchanged and its edits were citation removal, punctuation, spelling, compression and one generic rewritten stretch; a client then read the large aggregate diff as a successful voice transformation. Root cause: generated skills reach the model as canonical source-free signatures (#1986), identical for every vault, so no owner-specific evidence was ever sent, and no check judged the output. Revoice is now grounded in owner-authored style skills or the owner's `07-Voice/Register-Samples/` exemplars. Each sample is re-screened (self-authored, `voice_weight > 0`, tier admitted at the declared ceiling) and measured into a numeric style profile. A requested register or phase is always applied, from file or as its canonical signature, never silently dropped. A deterministic gate checks fidelity (headings, citations, footnotes and links preserved), per-section transformation (new wording *and* rebuilt sentences; a strong section cannot hide an unchanged one), the opening, and style shift toward the owner's profile. A failing first attempt gets exactly one retry with owner excerpts and fixed feedback. A rejected rewrite returns `status: "refused"` with closed `reason` (`no_owner_voice`, refused before any model call; `insufficient_transformation`; `fidelity_violation`) and a content-free `voice_check` (`diagnostics`, ratios, `unchanged_sections`, style distances, `owner_samples`, `attempts`), never the rejected text. `ok` responses gain the same `voice_check`. A detached voice refusal ends `succeeded` with that closed reason. No `/v1` route, capability or wire model moves; `0.29` stays served. |
| `0.29.0` | 2026-11-08 | **A durable job that meets content-lock contention reads `busy` (#2075, follow-up to #2066).** `GET /v1/jobs/{job_id}`'s closed `failure_code` vocabulary gains a second member, `busy`. An `llm` classification or `embeddings` link job whose pass timed out on the vault content-mutation lock used to end `failed` with `failure_code: null` — indistinguishable from an operator fault — although the synchronous `POST /v1/classifications` and `POST /v1/links` answer the same condition `503 temporarily_unavailable` since #2066. It now ends `failed` with `busy`: transient, resubmit the same request with backoff. The pass takes the lock before touching any fragment, and both passes are idempotent and resumable, so a resubmit converges. The code is matched by exact equality on the tools' fixed busy reason, and the job's private `failure_reason` (`refused: vault content mutation busy`) is unchanged; the link job, which used to hard-code a null code, now projects its refusal exactly as the classification job does. Each code is served from its own since-minor (`JOB_FAILURE_CODE_SINCE_MINOR_BY_CODE`): a caller declaring `0.26`–`0.28` is served `failure_code: null` for a busy job, byte-identical to before; a caller below `0.26` still sees no key; and `request_key_rejected` is still served from `0.26`. The fail-closed operator-side reasons (an unloadable embedding model, an unreachable LLM provider) stay codeless. `JobFailureCode` and the `JobStatusResponse.failure_code` description move in the bundle schema; no route, HTTP status, error code, `retry-policy.json` entry or MCP tool shape moves, no `CONTRACT_MODELS` entry is added, `0.28` stays served, and the OpenAPI golden advances deliberately. |
| `0.28.0` | 2026-11-04 | **A refused request key is the writer's to replace, on the synchronous routes too ([ADR-0015](../../creek-tools/docs/architecture/ADR/0015-request-scoped-byok-on-managed-vaults.md)).** When the vendor answers a writer's request-scoped key with `401`/`403` on `POST /v1/reflections` or `POST /v1/letters/{external_id}`, the route serves the new closed code `request_key_rejected` at HTTP **424** (Failed Dependency), disposition `terminal` in `retry-policy.json`, with one constant message about the key (`the writer's own provider key was refused by its vendor`). Both routes used to catch the typed `RequestKeyRejectedError` `0.26` introduced as a plain `RuntimeError` and serve `503 temporarily_unavailable`, so the consumer told the writer to wait and retry — which never clears a rejected key. `424` because the OpenAPI document carries one response object per status and `401`, `403`, `429` and `503` are each taken; the request failed because the vendor call it depended on did. The code is documented on those two routes only. A caller below `0.28` is served the `503 temporarily_unavailable` it has always received, byte-identical but for the correlation id, through `REQUEST_KEY_REJECTED_SINCE_MINOR` and the shared `served_error_code`; the operator's own refused key is unchanged. No MCP tool's shape moves (no MCP call carries a request key), no `CONTRACT_MODELS` entry is added, `0.27` stays served, and the OpenAPI golden advances deliberately. |
| `0.27.0` | 2026-10-31 | **The owner's export: `GET /v1/export` (#2033, adepthood#3579).** A thirteenth capability, `export`, pages through the owner's own vault-held content: every staged upload and attachment as its original bytes (`content_base64` + `sha256`), and every fragment file under `01-Fragments`, `09-Reference` and `11-Other-Authors` verbatim with its `tier`, primary `frequency`, `phase`, `source_platform` and originating `document_id`. It is the one `/v1` read that is **not ceiling-governed**: `intimate` content crosses (new closed enum `ExportTier`), so the route is served only to the vault's **sole** configured consumer — the single-owner configuration a managed vault mounts — and every other configuration is `403 privacy_refused` before the vault is read. `TierModel.intimate_never_egresses` keeps its `true` and now states its scope (ceiling-governed reads) and this one exception. Pages hold at most `limit` items (default 50, clamped to 200) and 10 MiB of raw content; a larger item is listed with `content_included: false`. Order is documents then fragments, each by the SHA-256 of its on-disk key, and `next_cursor` is `<d\|f>-<digest>` — restart-stable and naming no file. A vault that is absent or cannot be listed is `503 unavailable`. Each page appends a content-free `creek.export` audit entry. `0.26` and every earlier supported minor remain served without seeing or reaching the route. |
| `0.26.0` | 2026-10-28 | **A refused request key is fatal for an `llm` classification pass (#1877, [ADR-0015](../../creek-tools/docs/architecture/ADR/0015-request-scoped-byok-on-managed-vaults.md)).** When the vendor answers a writer's request-scoped key with `401`/`403`, the pass stops at the first refusal without retrying or dispatching the fragments not yet started, and `creek.classify` returns `{"status": "refused"}` with the fixed reason `the writer's request-scoped provider key was refused by its vendor` instead of an `ok` pass that classified nothing. On `/v1`, `GET /v1/jobs/{job_id}` gains `failure_code: "request_key_rejected" \| null` (closed enum `JobFailureCode`), so the consumer can ask the writer for a new key; every other outcome reports `null`. Callers below `0.26` see no `failure_code` and an unchanged `failed` body. `0.25` and every earlier supported minor remain served. |
| `0.25.0` | 2026-10-26 | Adds opt-in `reading-recommendations`: a bounded accessible course shortlist and current open/personal journal excerpts go through the existing generation router. Responses choose supplied IDs, cite a verified verbatim quote, explain relevance and benefit, and retain inference provenance. No BYOK forwarding, no generic fallback; short-lived vault-scoped coalesced caching is invalidated around journal mutation. Older minors remain served. |
| `0.24.0` | 2026-10-24 | **Authenticated agent MCP discovery (adepthood#3545).** `GET /v1/capabilities` adds `agent_mcp: {resource, authorization_server} \| null` from this allocation's actual mounted OAuth MCP configuration and public routing. Managed private TLS, legacy OAuth-free allocations, missing mounts and unavailable vaults report null. Earlier declared minors omit the field; unversioned discovery publishes it without changing the content minor a client already speaks. `0.23`, `0.22` and every earlier supported minor remain served. |
| `0.23.0` | 2026-10-24 | **MCP-only: `creek.revoice` (#1981).** Adds a `vault:desk` tool that rewrites caller-supplied text through the owner's voice skills without corpus retrieval or saving. Its prompt preserves meaning and claims; routing keys on the declared ceiling. A detached body's `creek.jobs.read` result is bounded, process-local, agent-bound and ceiling-checked; durable records remain counts-only. No `/v1` route, capability or wire model moves. `0.22` and all earlier supported minors stay served. |
| `0.22.0` | 2026-10-24 | **The HTTP adapter publishes `agent-activity` (#1968), and the MCP adapter audits one more refusal; no tool's arguments or return shape move.** `GET /v1/agent-activity` projects this adapter's audit chain onto content-free `{consumer, tool, at, outcome}` rows for the vault's owner, with `outcome` closed at `admitted \| refused` and every argument summary, path, fragment id and hash withheld. To make an agent's reach above `personal` visible there, `_BoundedFastMCP.call_tool` now audits a remote call refused by `admitted_ceiling` exactly as it audits an out-of-profile call (#1964): `"outcome": "refused"` under the tool name only, no argument summary, and the transport-default `open` ceiling rather than the one requested. The refusal itself is unchanged and still precedes dispatch. A detached composition's `accepted` / `completed` entries (#1966) are read as one call, not three. `0.21` remains served. |
| `0.21.0` | 2026-10-21 | **The HTTP adapter serves the admission refusal on the letter route too (#1903 step 6, [ADR-0016](../../creek-tools/docs/architecture/ADR/0016-shared-confidential-warm-inference-pool.md)); the MCP tool surface does not move.** `rate_limited` / HTTP 429 is now reachable on `POST /v1/letters/{external_id}` as well as on `POST /v1/reflections`, with the same code, message, envelope and advisory `Retry-After`. The cap did not move and never was per route: both routes resolve the one `generation` stage through the same provider chokepoint, so the refusal is the shared pool's admission decision or the writer's own request key's 429, and one budget was already answering both — what `0.19` left split was the reporting, since `ProviderRateLimitError` subclasses `RuntimeError` and the letter tool's broad catch collapsed a cap into `provider_unavailable`. Nothing is stored on that path, so a capped letter leaves the caller-owned id unwritten and a retry still answers `created`. No model, field, status or route is added; the refusal is withheld from callers below `0.21`, so every `0.20` letter response is byte-identical and `0.20` remains served. It is `0.21` and not `0.20` because `0.20` had already shipped for `keyless_inference` (#1938), and reusing a published minor to move a route's behaviour is the break this window exists to prevent. |
| `0.16.0` | 2026-09-11 | **The HTTP adapter gains consumer-scoped Journal withdrawal (#1799); the MCP tool surface does not move.** `DELETE /v1/journal-entries/{external_id}` is the idempotent destructive inverse of Journal upsert. It requires bearer identity, an explicit remote tier ceiling, and a negotiated `0.16` contract, but no request body or entry prose. A complete response means the caller's staged source, fragments, ledger/index/provenance references, and retrieval-facing derived state are absent; incomplete work is retryable and never reported as success. Foreign, unknown, already-withdrawn, and never-present identifiers are indistinguishable successes, so the route cannot be used as an ownership or existence oracle. The route, capability, and one closed response model widen the shared minor; `0.15` remains served without seeing or reaching them. |
| `0.20.0` | 2026-10-21 | #1938: `GET /v1/capabilities` gains `keyless_inference`, `false` when a model call carrying no writer key is certain to be refused before any model is dialled. Today that is exactly a managed vault with no shared pool pinned. `inference_pool: false` could not say it, because a self-connected vault running its own model reports the same. Withheld from callers below `0.20`, so `0.19` stays served byte-identically; no route, code, status or MCP tool moves, and the OpenAPI golden advances deliberately. |
| `0.19.0` | 2026-10-21 | **The HTTP adapter publishes inference provenance and the shared pool's admission refusal (#1894, [ADR-0016](../../creek-tools/docs/architecture/ADR/0016-shared-confidential-warm-inference-pool.md)); the MCP tool surface does not move.** `inference_source` on `ReflectionResponse`, `LetterResponse` and `ClassificationResponse` names the route that answered — `pool:creek`, `pool:attested:<vendor>`, `request_key:<vendor>` or `local` — and is absent rather than guessed when no route this vocabulary names served, or when no model was called at all. `GET /v1/capabilities` gains `inference_pool`. The `rate_limited` code joins the closed vocabulary at HTTP 429 with disposition `retry_with_backoff` and an advisory `Retry-After`. All three are withheld from callers below `0.19`, which keep receiving `temporarily_unavailable` for a shed request, so `0.18` remains served byte-identically. No MCP tool's arguments or return shape moves; the minor is shared, which is why this row exists here. |
| `0.18.0` | 2026-10-16 | **The HTTP adapter accepts a writer's request-scoped provider key on a managed vault (#1873, [ADR-0015](../../creek-tools/docs/architecture/ADR/0015-request-scoped-byok-on-managed-vaults.md)); the MCP tool surface does not move.** `POST /v1/reflections`, `POST /v1/letters/{external_id}` and `POST /v1/classifications` publish two optional headers, `X-Creek-Provider` (`anthropic` \| `openai`) and `X-Creek-Provider-Key`. On a managed vault the key powers that request's OPEN and PERSONAL model calls through the vault's own grounding, voice and classification pipeline; INTIMATE is still forced local or refused by the router chokepoint, the operator's own cloud key stays refused, and the key is never stored, logged or echoed. `GET /v1/capabilities` gains `request_key_providers`, withheld from callers below `0.18`. `0.17` remains served byte-identically. |
| `0.17.0` | 2026-10-14 | **The HTTP adapter gains vault-written Voice Draft letters (#1862); the MCP tool surface does not move.** `POST /v1/letters/{external_id}` expands one margin note into its letter inside the vault, so a vault-bound writer's letter never needs an app-side provider. The request carries the caller's own entry, note and entry tier (never `intimate`); a tier above the declared ceiling is `privacy_refused` before any model, acute distress in the entry or note is a `200` care escalation, and generation routes through the same tier-keyed `generation` chokepoint as reflection, so an intimate-routed call is forced local or refused and a cloud provider is built only with cloud consent. The letter is stored as the AI-attributed Voice Draft at the same caller-owned id (retractable by `DELETE /v1/voice-drafts/{external_id}`), first-writer-wins, and a repeat returns the stored letter as `unchanged` with no second model call. The route, capability and three closed models widen the shared minor; `0.16` remains served without seeing or reaching them. |
| `0.15.0` | 2026-09-06 | **The HTTP adapter gains the `voice-drafts` capability (#1727); the MCP tool surface does not move.** `PUT`, `GET`, and `DELETE /v1/voice-drafts/{external_id}` create/update, recall, and retract one caller-keyed AI-authored draft. The stored fragment is fixed to `source.author=ai`, `source.author_slug=ai-as-user`, and `voice_weight=0.0` under `11-Other-Authors/ai-as-user`, so retrieval can see it and owner-voice generation cannot treat it as the user's words. The same id updates one deterministic slot; reads and mutations enforce the canonical ceiling; deletion supports retraction when the source becomes intimate without transmitting intimate prose. The three routes, capability, and five models widen the shared contract minor. `0.14` remains served, and is neither shown nor allowed to call the resource through the same since-minor gate. |
| `0.14.0` | 2026-09-05 | **The pipeline gains a durable asynchronous job surface (#1605).** `POST /v1/classifications` admits `method=llm` and `POST /v1/links` admits `method=embeddings`; both durably persist a consumer-bound job before answering `202 {status, job_id, state}`. `GET /v1/jobs/{job_id}` reports the closed `queued` / `running` / `succeeded` / `failed` lifecycle and, on success, the same counts-only classification or link model the synchronous route returns. Existing `rules`, `temporal`, `eddies`, and `threads` requests retain byte-identical `200` responses. Active records owned by a prior server instance become terminal `failed` after restart rather than looking live forever. Status responses carry no fragment id, path, title, prose, or tool error, and another authenticated consumer receives the same `unavailable` refusal as an unknown id. Admission permits one active detached pipeline job per authenticated consumer; another long-method request receives static `unavailable` until the worker finishes, bounding the otherwise-cheap `202` fan-out. The event loop alone mutates the admission sets, and status workers receive immutable snapshots. The detached classification worker calls the existing `classify_tool`, so cloud-enabled jobs still pass every intimate fragment through `ModelRouter._enforce_local_for_intimate`; an HTTP-level test observes that an intimate fragment reaches only the local provider. The new route, two enum members, `202` shape, and two wire models widen the HTTP contract, so the minor moves and `SUPPORTED_CONTRACT_MINORS` widens to keep `0.13` served. |
| *(no contract change)* | 2026-08-21 | **The handshake stops misreporting the channel (#1583).** `creek.handshake` held `TRANSPORT = "stdio"` as a module-level literal and emitted it unconditionally, so a consumer connected over authenticated streamable-HTTP was told `"transport": "stdio"`; and `tier_model.ceilings` published all four `TierCeiling` members to that same consumer, advertising `intimate` and `all` when `REMOTE_ADMITTED_CEILINGS` refuses both before dispatch. Both now answer from the channel the server was actually started on: `creek_mcp.policy.Transport` is the single place the two channel names are written down, `--transport`'s argparse choices read it, `build_server(transport=...)` requires it with no default, and a `token_verifier` on a non-network transport is refused at build time rather than served. **No minor.** Nothing was added, removed or renamed — two values that were already published stopped being false, and this document said in the same breath that neither could be trusted ('`transport` is the hardcoded literal … and must not be trusted'), so no conforming consumer could have depended on the old answers. `docs/contracts/adepthood-v1/manifest.json` does not carry the handshake payload at all, so a hash-pinned `/v1` consumer sees nothing move. Resolves [Open question 5](#open-questions-resolve-before-accepted). |
| *(no contract change)* | 2026-08-21 | **Documentation truth-up (#875/#1094).** The Creek copy now describes the shipped surface. No tool, shape, status, error code or version moved — this row records a doc catching up, not a contract event. The header's `Contract version` was corrected from a stale `0.4.0` to `0.9.0`; `creek_mcp/contract.py` has always been the runtime source of truth, so **the five-minor jump in the header is one stale string being fixed, not five contract events landing at once**. Four of the intervening minors had no row below either, and this truth-up writes them: `0.5.0` (#1372), `0.6.0` (#1453) and `0.7.0` (#1494) each moved the MCP tool surface and belonged in this document all along, while `0.8.0` (#1524) is `/v1`-only and is recorded because the minor is shared. Substantively: the *Planned* labels on `creek.reflect` (#751), `creek.wheel` (#752), the Adepthood-journal path (now `creek.journal`, #754) and the Creek-side care guardrail (#753) are replaced by statements of fact, all four issues being closed; the network transport and per-consumer bearer auth (#755, closed) replace "out of scope for this contract version"; `creek.upload` and `drive-connector` join the capability record; and the **remote tier cap** — `REMOTE_ADMITTED_CEILINGS`, which admits only `open`/`personal` for a network caller and was absent from this document entirely — is now written down, under its real name and module. Status stays `Draft`: the intimate-transit divergence in [Open questions](#open-questions-resolve-before-accepted) blocks `Accepted` on both sides. Five machine-checked fences now pin the version strings, the capability→tool table, the handshake example, the transport table and the remote-ceiling constant against live code. |
| `0.13.0` | 2026-09-01 | **One new read-only MCP tool, `creek.classify.entry` (#874).** `creek.classify.entry(entry_ref, privacy_tier_ceiling)` reports the classification a named fragment **already carries on disk** — `frequency`, `phase`, `privacy_tier` and `classification_method` — and computes nothing: no rule classifier on demand, no LLM, no persisted verdict. The tool surface widened, so the minor moves; it cannot be a patch, because a consumer negotiating capabilities meets a tool name it never agreed to. **No `/v1` route, capability, wire model, error code, status or schema moves**, which makes this the same kind of pure MCP-surface bump as `0.3.0`, `0.4.0`, `0.6.0`, `0.7.0` and `0.12.0`. `SUPPORTED_CONTRACT_MINORS` widens to keep `0.12` and everything below it served. **What it closes**: a consumer could write a journal entry and could not ask what the ontology made of it. `creek.journal` already returns `fragment_id` as a required field on both transports, so `journal → fragment_id → creek.classify.entry` is a complete round trip with zero change to the journal surface — which is why the capability landed as a sibling tool rather than as an inline field on `creek.journal`, where it would have been a constant in disguise: ingest never runs the frequency/phase classifier, so the answer would have read `unclassified` on every call forever. That fact is now **published** rather than merely true, and `classification_method` is what makes it legible — the stamp is written unconditionally by any classify write, so `rules` with `frequency: unclassified` means *a pass ran and could not classify this*, while `none` means *no pass has run*, whose remedy is the `0.10.0` route: run `creek.classify` or `POST /v1/classifications`, then read. Nothing new is disclosed — the four published values are bounded enum-valued strings already served at strictly broader granularity by `creek.state.render`, `creek.wheel` and the compiled layer, and strictly less than `creek.reflect`, which returns model-generated prose grounded in the fragment *body*, already publishes over the same id namespace. The tool is `GATED` on the shared `refuse_above_ceiling` primitive against the fragment's current **persisted** tier, never a caller-declared one, failing closed to `intimate` for an id that resolves to nothing (a fragment with no `privacy_tier` key did so too until [ADR-0021](../../creek-tools/docs/architecture/ADR/0021-the-owner-sets-the-privacy-level.md), and reads as `personal` since); and `classification_method` is clamped to the three published methods rather than echoed, because raw frontmatter is arbitrary user-controlled bytes. |
| `0.12.0` | 2026-09-01 | **`creek.redact.scan`'s `statistics` object gains a fifth key, `files_skipped_symlink` (#1292).** It is the count of symlinked children the scan declined unopened because their target resolves outside the scanned root — the counter #1087 added to `ScanSummary` and rendered into `report_markdown`, which never reached the wire, so a consumer was told how many files were skipped as binary and by extension and never how many were declined for pointing out of the subtree. A tool's return shape moved, so the minor moves; it cannot be a patch, because a client validating the payload closed meets a key it never negotiated. **No `/v1` route, capability, wire model, error code or status moves**, which makes this the same kind of pure MCP-surface bump as `0.3.0`, `0.4.0`, `0.6.0` and `0.7.0`. `SUPPORTED_CONTRACT_MINORS` widens to keep `0.11` and everything below it served. **The key is unconditional on the wire while the markdown row stays conditional on being non-zero, deliberately**: a report line that fires on every scan is noise for a human reader, while a typed field whose presence varies is a second contract for a machine one. Nothing new is disclosed — the counter is a bare integer carrying no path, filename, target name or PII type; the identical count already reached the identical audience through `report_markdown`; and a refusal still carries the canonical four keys with no `statistics` block at all, so it cannot become a skip-count oracle over a subtree the caller was refused. |
| `0.11.0` | 2026-08-22 | **No MCP surface moved.** The shared minor advances because `/v1` publishes two more routes under the existing `drive-connector` capability — `POST /v1/connectors/drive/authorizations` and `POST /v1/connectors/drive/authorizations/{state}` (#1568) — which close the last unmet clause of the seeding epic: connecting Google Drive over the network, with no CLI and no shell access on the vault host. Until now the first authorisation was `creek gdrive --download`, whose `InstalledAppFlow.run_local_server(port=0)` opens a browser **on the server**. No new capability name, for the reason `drive-connector` already bundles status with sync: a consumer cannot usefully negotiate "may I sync" apart from "may I connect". `SUPPORTED_CONTRACT_MINORS` widens to keep `0.10` and everything below it served. See ADR-0012 for why the OAuth redirect stays at the caller rather than becoming a callback route here. |
| `0.10.0` | 2026-08-22 | `creek.classify` gains a `retier` argument and a `retiered` counter on its result, and the shared minor moves with it (#1570). `retier` re-derives the privacy tier of a fragment that already carries a concrete one and persists the new verdict only when it is **stricter** — the escalate-only merge `creek classify --retier` has had since #1106, now reachable from an adapter. It is the only way a caller who declared the wrong tier at write time can be corrected, which matters because `creek.upload` and `POST /v1/uploads` have required an explicit `tier` since #1494/#1497 and never re-derive it. The same minor publishes the seventh `/v1` capability, `pipeline`, over `POST /v1/classifications` and `POST /v1/links`, closing the seeding gap where a network-seeded vault could be ingested but never classified or linked; it is additive for the same reason every capability bump since `0.8.0` has been, because both halves read `CAPABILITY_SINCE_MINOR`. `SUPPORTED_CONTRACT_MINORS` widens to keep `0.9` served. **The first double-digit minor**: `minor_at_least` compares componentwise as integers, because read as text `"0.10"` sorts below `"0.8"`. |
| `0.9.0` | 2026-08-19 | `creek.reflect` and `POST /v1/reflections` may carry two **optional** fields, `related_praxis` and `related_eddies`, naming the compiled-layer structures the reflected entry belongs to (#873). Two wire models (`RelatedPraxis` / `RelatedEddy`) and their schemas join the published bundle. No route, capability, error code, or *required* field moves, so `SUPPORTED_CONTRACT_MINORS` widens rather than shifts and a `0.8` client keeps being served — byte-identically whenever nothing qualified, since the route omits both keys when they are absent. Admission is stricter than for a fragment: a compiled page is published only when every fragment it was compiled from is within the caller's ceiling, and a page whose provenance cannot be enumerated in full is withheld. See [The compiled layer on the reflection surface](#the-compiled-layer-on-the-reflection-surface-contract-090-873). The same minor publishes the sixth `/v1` capability, `drive-connector` (#1527), over the existing read-only Google Drive connector; it is additive for the same reason, because both halves read `CAPABILITY_SINCE_MINOR`. |
| `0.8.0` | 2026-08-18 | `/v1` publishes a fifth capability, `upload`, served by `POST /v1/uploads` (#1524). **No MCP surface moved**: `creek.upload` has existed since `0.3.0` and this minor only gives the HTTP adapter a door onto the same `upload_tool` — staging, extension dispatch, the ledger-backed `run_ingest`, the write-tier gate and the audit append are unchanged. The row is here because the contract minor is *shared* between the two adapters, not because an MCP client sees anything new. `SUPPORTED_CONTRACT_MINORS` widens rather than shifts. The full HTTP-side account, including the `unsupported_source` error code and the per-route body cap, is in the [sibling ADR](./2026-07-31-adepthood-http-application-api.md#change-log). |
| `0.7.0` | 2026-08-13 | **`tier` becomes mandatory on `creek.journal` and `creek.upload`** (#1494). Both verbs declared `tier: str = "open"` twice each — once on the tool function and again on the `build_server` wrapper MCP clients actually reach — so a client that omitted the field had its content filed at `open` and was told so nowhere, and `privacy_tier_ceiling` could not catch it because a defaulted `open` is trivially within an `open` caller's own ceiling. Both now refuse before anything is staged, ingested or audited, with the shared `TIER_REQUIRED_REASON` (`creek_mcp/tier_ceiling.py`): *"tier is required; pass open\|personal\|intimate explicitly"* (`creek_mcp/tools/journal.py`, `creek_mcp/tools/upload.py`). The same row covers **`creek.save`**, which took the identical break in [#1495](https://github.com/Geoffe-Ga/Creek-Vault/issues/1495) one commit earlier and shipped without a bump — recorded retroactively because that was a miss, not a precedent. An input becoming *required* is a break, so it cannot carry less than a minor. **No `/v1` shape moved** — `JournalUpsertRequest.tier` never had a default — so `SUPPORTED_CONTRACT_MINORS` widens rather than shifts and a `0.6`-pinned HTTP client is unaffected. |
| `0.6.0` | 2026-08-13 | `creek.purge.*` results gain two integer counters (#1453): `ledger_rows_removed`, the ingest-ledger rows a scoped purge physically erased, and `meta_artifacts_removed`, the files a whole-vault purge destroyed under `00-Creek-Meta/` under its new deny-by-default sweep. `_result_payload` forwards every field of `PurgeResult` (`creek_mcp/tools/purge.py`), so both reach the wire with no payload code change — which is why the minor has to move rather than why it need not: a client validating the payload closed would otherwise meet two keys it never negotiated. **No `/v1` shape moved**; `SUPPORTED_CONTRACT_MINORS` widens. Neither counter can carry vault content: both are plain integers, and the sweep's record of *what* it destroyed never leaves the vault's audit log. |
| `0.5.0` | 2026-08-12 | **Three MCP tools' return shapes changed** (#1372). `creek.link` now reports `largest_cluster_fragments`, `clusters_split` and `oversized_discarded` — the cluster-health diagnostics `creek link` already printed to its console, a discarded fragment being data loss (`creek_mcp/tools/link.py`). `creek.journal` and `creek.upload` now report `warnings`, the ingest run's content-free advisory channel. That is what carries the minor, by `contract.py`'s own rule: a tool's return shape moved. **Unlike `0.3.0`, `0.4.0`, `0.6.0` and `0.7.0`, a `/v1` shape moved too** — `JournalUpsertResponse` gained an *optional* `warnings` field — so the compatibility argument for that half is the sibling ADR's; here it is enough that `SUPPORTED_CONTRACT_MINORS` widens rather than shifts. Every advisory crossing this boundary is content-free *by construction at the producer*: the operator-facing warning channel interpolates real vault fragment ids the caller's ceiling may not admit, so those reach the CLI console only, never a remote caller. |
| `0.4.0` | 2026-08-08 | `creek.purge.*` gains a third status, `partial` (#1246). An erasure that finished but fell short — a fragment whose body is not valid UTF-8 skips the content-keyed `07-Voice` sweep, so a profile may still quote it — used to be reported over MCP as unqualified `ok`, while `purge.jsonl` recorded `status="partial"` and the CLI said so in red. The payload is now derived from `PurgeResult` rather than a hand-picked subset, so all six previously-dropped fields reach the caller (`embeddings_removed`, `provenance_scrubbed`, `intimate_stubs_removed`, `journal_staged_removed`, `voice_artifacts_removed`, `voice_body_undecodable` — the last names the fragments the sweep could not reach). A tool's return shape moved, so the contract minor moves. `refused` and `ok` keep their spellings; a client that does not know `partial` falls through its branches rather than reading an incomplete erasure as a clean one. No `/v1` shape changed — `creek.purge.*` is elevated-token-gated and out of the Adepthood surface — so the HTTP adapter keeps serving `0.3` and `0.2` alongside `0.4` (`SUPPORTED_CONTRACT_MINORS`). |
| `0.3.0` | 2026-08-08 | `creek.upload` joins the tool surface (#1023): one document's base64 bytes are staged under `00-Creek-Meta/adepthood/uploads/`, routed to an ingestor by extension, and ingested through the `upload` ledger so the staged bytes carry an `origin_key` and fall inside the RTBF purge sweep. A capability was added, so the contract minor moves. Nothing existing changed shape: the `/v1` HTTP adapter keeps serving contract minor `0.2` alongside `0.3` (`SUPPORTED_CONTRACT_MINORS`), and no existing tool's arguments or return shape were touched. |
| `0.2.0` | 2026-07-30 | `unclassified` (untiered) content now ranks with `personal`, not `open`, on the MCP ceiling — matching `creek.classify.privacy_filter` since #876 (#961). `open`-ceiling consumers no longer read untiered content; remedy is `creek classify`. See the amendment note under [Tier ceiling semantics](#tier-ceiling-semantics). |
| `0.1.0` | 2026-06-30 | Initial draft, mirroring `adepthood#950`. Enumerates capabilities, maps to existing (`creek.ingest`, `creek.classify`) and planned (`creek.handshake`/`reflect`/`wheel`) tools, fixes tier/care/auth/transport semantics, pins ontology version. |

> **Every minor from `0.1.0` to `0.69.0` has a row above**, including the four
> — `0.5.0`, `0.6.0`, `0.7.0`, `0.8.0` — that this document omitted until
> 2026-08-21. Three of them moved the MCP surface and belonged here all along:
> `0.5.0` changed `creek.link` / `creek.journal` / `creek.upload` return
> shapes, `0.6.0` added two `creek.purge.*` counters, and `0.7.0` made `tier`
> mandatory on the write verbs. Only `0.8.0` is `/v1`-only, and it is recorded
> here anyway because the minor is shared between the two adapters. Where a row
> concerns the HTTP half, the fuller account is in the [sibling ADR's change
> log](./2026-07-31-adepthood-http-application-api.md#change-log).
> `SUPPORTED_CONTRACT_MINORS` (`creek_mcp/api/models.py`) is the authority on
> which minors are served, and it currently spans `0.2`–`0.26`.
