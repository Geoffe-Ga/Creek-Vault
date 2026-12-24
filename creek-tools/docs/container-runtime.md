# Single-vault container runtime

The repository root `Dockerfile` packages exactly one `creek-tools-api`
process for exactly one consumer identity and one durable vault. The image is
disposable. Every writable Creek artifact—configuration, staged input, audit
state, and vault content—lives below the explicitly mounted `/vault` tree.

This runtime is the storage and API primitive selected by ADR-0013. Under the
ordinary-Fly MVP in
[ADR-0014](architecture/ADR/0014-provider-managed-custody-for-ordinary-fly.md),
the mounted provider volume supplies encryption at rest. There is no user-held
passphrase or recovery key: Fly and a sufficiently privileged Creek operator
can read mounted bytes, and Fly supplies the unlock capability across
scale-to-zero restarts. Do not describe this image as operator-blind,
end-to-end encrypted, no-escrow, or user-recoverable. INTIMATE content remains
local until a future runtime proves the complete attested custody design.

## Build and identify the image

Build from the repository root. The Python base uses an exact patch release and
immutable multi-platform digest, and Python dependencies come from `uv.lock`.

```console
docker build --tag creek-vault:local .
docker image inspect creek-vault:local --format '{{.Id}}'
```

The image installs the base dependencies plus exactly these extras: `anthropic`
and `openai` (the request-key vendors), `documents`, `spreadsheets` and
`presentations` (the `POST /v1/uploads` parsers), and `embeddings-cache`
(`numpy` and `pyarrow`, so the pool-route bulk link pass behind `POST /v1/links`
can compute resonances and persist `00-Creek-Meta/embeddings.parquet`). The
local embedding model (`embeddings`: `sentence-transformers` and the torch stack)
and OCR are deliberately absent; a managed vault embeds through the attested
pool (ADR-0018). `tests/test_container_image_contract.py` pins the set and walks
`uv.lock` to prove the model stack stays out.

The build compiles the standard library, the dependencies and Creek to bytecode.
The runtime user cannot write beside the source, so anything left out is compiled
again on every start, and a vault that stops when idle starts often. The files
are `unchecked-hash`, never checked against their source: change code by building
a new image, not by editing a running one.

Record the resulting image digest with deployment metadata. A tag is a human
label; the digest is the image identity suitable for the measured-image work
that follows this runtime.

## Create the mounted inputs

Create one persistent volume and one secret directory per user. Never reuse a
volume or consumer token between two users.

```console
docker volume create creek-user-001
mkdir -p ./run-secrets
openssl rand -base64 48 | sed 's/^/adepthood=/' > ./run-secrets/creek_consumer_tokens
openssl req -x509 -newkey rsa:3072 -nodes \
  -keyout ./run-secrets/tls.key -out ./run-secrets/tls.crt \
  -days 30 -subj '/CN=127.0.0.1' -addext 'subjectAltName=IP:127.0.0.1'
sudo chown -R 10001:10001 ./run-secrets
sudo chmod 0511 ./run-secrets
sudo chmod 0400 ./run-secrets/creek_consumer_tokens ./run-secrets/tls.key
sudo chmod 0444 ./run-secrets/tls.crt
```

The image runs as UID/GID `10001:10001`. Bind mounts retain host ownership, so
the `chown` step is required: owner-only mode `0400` is secure and readable by
the container only when UID 10001 owns the file. Directory mode `0511` lets an
operator pass the public certificate to `curl` by its known name without
allowing directory listing; the bearer registry and private key remain
owner-only. Apply equivalent ownership and permissions when a secret manager
materializes these files.

The token file uses Creek's existing registry format:
`consumer=current-token`. During rotation, two tokens for that same consumer
may temporarily be comma-separated. A semicolon would add a second consumer,
which this image refuses.

The running container follows this file (#1965): an edit is picked up within
5 s, with no restart, so rotating or revoking the consumer's token is an edit.
A file the container would refuse at boot is refused on reload too — named on
stderr without the token, with the previous set still serving — and so is one
naming a different consumer. Mount the secret *directory*, as above, so a
secret manager's write-and-rename reaches the container. The steps are the
rotation runbook in [`mcp.md`](mcp.md#rotating-a-consumers-secret-no-downtime).

Credentials must arrive through `/run/secrets`; do not use environment values,
Docker build arguments, command arguments, or image layers. The only supported
environment settings are non-secret paths and the port:

| Setting | Default | Purpose |
|---|---|---|
| `CREEK_CONTAINER_VAULT_PATH` | `/vault` | Exact durable mount point |
| `CREEK_CONTAINER_CONFIG_FILE` | `/vault/00-Creek-Meta/creek_config.yaml` | Optional explicit read-only config file |
| `CREEK_CONTAINER_CONSUMER_TOKENS_FILE` | `/run/secrets/creek_consumer_tokens` | Consumer registry secret path |
| `CREEK_CONTAINER_TLS_CERT_FILE` | `/run/secrets/tls.crt` | TLS certificate path |
| `CREEK_CONTAINER_TLS_KEY_FILE` | `/run/secrets/tls.key` | TLS private-key path |
| `CREEK_CONTAINER_PORT` | `8823` | HTTPS listener port |

An explicit config file must exist and its `vault_path` must resolve to the
mounted vault. This prevents configuration from redirecting writes into the
image root.

## First boot and restart

Run with a read-only root filesystem, a small disposable `/tmp`, no added
privileges, and explicit mounts:

```console
docker run --detach --name creek-user-001 \
  --read-only --tmpfs /tmp:rw,noexec,nosuid,size=32m \
  --security-opt no-new-privileges \
  --publish 127.0.0.1:8823:8823 \
  --mount source=creek-user-001,target=/vault \
  --mount type=bind,src="$PWD/run-secrets",dst=/run/secrets,readonly \
  creek-vault:local
```

On first boot, and only when `/vault` is both mounted and completely empty,
the entry point deploys the canonical Creek scaffold and writes a config whose
`vault_path` is `/vault`. Every later start validates that config and makes no
bootstrap write. A nonempty volume missing its config is refused untouched;
an unmounted `/vault` is also refused. This is intentionally stricter than
trying to repair ambiguous storage automatically.

Restarting the same container or creating a replacement container over the
same volume preserves content and accepts the same mounted credential:

```console
docker restart creek-user-001
```

For a second user, create a second volume and second secret directory and run a
second container. Never mount one user's volume into another user's container.

## Health and readiness

The image healthcheck performs the deepest probe. Operators can inspect each
layer independently without putting a credential in process arguments:

```console
docker exec creek-user-001 python -m creek_mcp.container_health --check process
docker exec creek-user-001 python -m creek_mcp.container_health --check volume
docker exec creek-user-001 python -m creek_mcp.container_health --check ready
```

The states are deliberately distinct:

- `process-up` / `process-down`: whether the loopback API socket accepts a connection.
- `vault-mounted` / `vault-unmounted`: whether the configured vault is still an exact Linux mount point.
- `v1-ready` / `v1-unready`: whether authenticated TLS `GET /v1/health` returns the pinned healthy response after the first two gates pass.

Exit codes are `0` for a satisfied target, `20` for process-down, `21` for an
unmounted vault, and `22` for an unready `/v1` application.

### Storage-ready is not model-ready

`--check ready` is **storage** readiness only. It stays the image
`HEALTHCHECK` default, and it never consults a model. A separate target asks
whether the pinned local model can generate:

```console
docker exec creek-user-001 python -m creek_mcp.container_health --check model
```

| State | Exit | Meaning |
|---|---|---|
| `model-ready` | `0` | The loopback runtime serves the pinned model at its pinned digest **and** completed a fixed synthetic canary prompt |
| `runtime-down` | `23` | The loopback runtime did not answer, answered non-200, or returned an unreadable inventory |
| `model-missing` | `24` | No model package is configured, the manifest failed to load, or the runtime does not list the pinned tag |
| `model-digest-mismatch` | `25` | The pinned tag is listed, but at another (or no) digest |
| `generation-failed` | `26` | The inventory matched, but the canary generation errored or returned nothing |

The model probe does not read the vault or its config. It sends only the
constant canary prompt to the runtime at `http://localhost:11434`, and it
prints one state line with no logging. A broken container environment under
`--check model` reports `model-missing`, never a storage state.

**The image ships no model runtime yet.** Until a runtime and model are
selected and installed (Creek-Vault#1849, gated on the #1850 capacity
decision), `--check model` reports `model-missing` (no package configured) or
`runtime-down`. An existing storage-only vault therefore stays storage-ready
and model-unavailable. `/v1/health` stays the constant described in the
2026-07-31 HTTP application API ADR, and it carries no model state.

### Model package manifest

A model package is pinned by a JSON manifest that the operator mounts
**outside `/vault`** and names with `CREEK_MODEL_PACKAGE_FILE`. Keeping it
outside the vault means a vault-config edit can neither set nor loosen the
pin. Every field is required, and the loader refuses a missing, unpinned or
malformed field:

- runtime name, exact version and digest;
- a model tag that is explicit and not `latest`;
- the weights' SHA-256;
- the digest the runtime's inventory reports;
- quantization, parameter count and size in bytes;
- the SPDX licence id and an `https` licence URL.

The approved-licence allowlist (`APPROVED_MODEL_LICENSES` in
`creek_mcp/model_package.py`) is **empty** until the owner approves a licence.
Until then every manifest is refused and the model stays unavailable.

To verify a weights file against the configured manifest:

```console
python -m creek_mcp.model_package verify --weights /path/to/weights
```

The command streams SHA-256 over the file and prints one of `verified`,
`missing`, `size-mismatch` or `digest-mismatch`. It exits `0` only for
`verified`, and `27` otherwise. A truncated, partial, substituted or
mid-read-modified blob is never verified.

### Managed vaults are local-only

A vault that Adepthood provisions carries `CREEK_MANAGED_VAULT=1` in its Fly
Machine config. Any value counts, so `0` or an empty string still marks the
vault as managed; only removing the variable from the machine config lifts it,
and the provisioner rejects a Machine whose marker has drifted. With the
marker present, the container refuses to start while `CREEK_CLOUD_CONSENT` or
the legacy `CREEK_ANTHROPIC_CONSENT` holds consent (`1`, `true` or `yes`). It
prints `creek-container: startup refused`, names the variable but never its
value, and exits `2`. While a managed vault serves, cloud consent stays off
even if a consent variable, or the removal of the marker, appears after boot.

A self-connected container never carries the marker, so its owner's
`CREEK_CLOUD_CONSENT` opt-in keeps working exactly as before.

**An OAuth resource server for Adepthood-authorized agents (#1974).** When
the control plane is configured with Adepthood's issuer, every vault it
provisions also carries `CREEK_MCP_RESOURCE_URL` and
`CREEK_MCP_AUTHORIZATION_SERVER` in its Machine config, so its `/mcp` accepts
an agent's access token and its
`/.well-known/oauth-protected-resource/mcp` names its own resource URL and
Adepthood's issuer ([mcp.md](mcp.md#signing-in-through-adepthood-oauth-on-mcp-1963)).
The resource URL is the vault URL handed to Adepthood with `/v1` replaced by
`/mcp` — on the pilot, `https://<pilot>.fly.dev/mcp`, shared by every pilot
vault — so the marker's subject pin is what keeps one person's token off
another's vault: a managed vault accepts only a token whose `sub` is the
consumer identity its mounted secret names. Both values come from the
activation's own encrypted record, not fleet policy, and a vault provisioned
before #1974 carries neither until it is rolled
([provisioning-control-plane.md](provisioning-control-plane.md#mcp-oauth-settings-per-activation-1974)).

**Amended 2026-10-16 ([ADR-0015](architecture/ADR/0015-request-scoped-byok-on-managed-vaults.md)):
a writer's request-scoped key.** The latch above governs the *operator's*
cloud key and still holds. A `/v1` request that carries the writer's own key
(`X-Creek-Provider: anthropic|openai` and `X-Creek-Provider-Key`) on
`POST /v1/reflections`, `POST /v1/letters/{external_id}` or
`POST /v1/classifications` is answered by that vendor, for OPEN and PERSONAL
content, for that request only. The provider holding the key never reads the
environment for a key or for consent, so setting a consent variable still does
nothing but refuse startup. INTIMATE is forced onto the loopback model below or
refused, and the key never reaches disk, a log line, an audit record or an
error body. A self-connected container ignores the headers.

### Loopback-only Ollama in container mode

> **Amended by [ADR-0016](architecture/ADR/0016-shared-confidential-warm-inference-pool.md)
> (#1894).** Loopback-only remains the rule for Ollama, and a single-container
> self-hosted vault is unchanged. A *managed* vault, though, ships no inference
> runtime at all — a 1 GB Machine cannot hold a model — so it has one
> destination beyond loopback: the shared confidential warm-inference pool,
> reached through the `pool` provider and
> `creek/classify/llm/pool_boundary.py`. Its address is `CREEK_POOL_URL`, read
> from the Machine environment and settable from no vault config, and it is
> the *only* such destination: any other host, IP literal or config-supplied
> URL is refused with a fixed, URL-free message, and nothing outside that
> boundary module may build an HTTP client for it
> (`tests/test_ollama_endpoint_invariant.py` enforces both halves). The pool
> dials with `http.client`, which reads no proxy variable and follows no
> redirect; it has a 1 s connect and 12 s request timeout, never beyond the
> vault request's remaining budget, **no retries**, and a cancel handle that
> closes the socket so a cancelled dial does not outlive the answer. The pool
> is pinned to the same manifest the local model uses, by `model_name` and
> `runtime_inventory_digest`, and `creek-container-health --check pool`
> reports that identity without ever asking the pool to generate. INTIMATE
> never routes there: the pool is `intimate_eligible = False`, so the one
> `ModelRouter` chokepoint forces it local or refuses before any dial.

In a container, every LLM stage's `ollama_url` must be a literal loopback
address (`localhost`, `127.0.0.0/8` or `[::1]`), whatever the stage's
provider. The Ollama provider is labelled local, so its endpoint must actually
be local. Two layers enforce this:

- **At startup**, a config with a non-loopback stage is refused. The refusal
  names the stage, never the URL. **This deliberately breaks a self-hosted
  container that points at a LAN Ollama.** Run the runtime inside the
  container's loopback instead.
- **At dial time**, the serving process sets `CREEK_OLLAMA_LOOPBACK_ONLY=1`,
  so a vault-config edit after boot cannot reach a remote host.
- **Per request, on the model**, every path that shows vault content to a
  model is served only by the pinned model. These paths are reflection,
  compile, draft, the Writing Desk's voice client and `--method llm`
  classification (`POST /v1/classifications`). Each one refuses unless a model
  package is configured and its stage resolves to an Ollama provider on a
  loopback URL, or to the shared inference pool on its one pinned
  destination, with the pinned model tag at the pinned digest. Any other
  stage (Anthropic, OpenAI, Gemini or enclave) is refused before any
  dial, whether or not a key and consent are present. Without a manifest,
  these paths are unavailable in a container rather than served by an unpinned
  or cloud model. Refusals keep each path's existing shape: reflection,
  compile and draft return their usual "provider unavailable" refusal, the
  Writing Desk renders deterministically, and classification returns its usual
  provider-unavailable refusal (`internal_error` on `/v1`). The same rule
  applies outside a container whenever `CREEK_MODEL_PACKAGE_FILE` is set.
  Without that variable and outside a container, nothing changes: a
  self-hoster's own cloud key keeps working. The rule lives in
  `creek_mcp/model_pin.py`.
- **On the transport**, every Ollama request ignores `HTTP_PROXY`,
  `HTTPS_PROXY`, `ALL_PROXY` and `NO_PROXY`, in and out of containers. A
  loopback URL therefore cannot be relayed to a proxy host. An operator who
  needs a proxy for other egress keeps it, and Ollama traffic is not sent
  through it. TLS trust still follows `SSL_CERT_FILE` (or, when that is
  unset, `SSL_CERT_DIR`), so an HTTPS Ollama behind a private CA keeps
  working. With neither set, the bundled certifi roots apply. `.netrc`
  credentials are never read for Ollama.

## Backup, restore, and deletion

Stop the container before taking a provider volume snapshot. Restore into a new
encrypted volume, attach it at `/vault`, mount the same secret files, and start
the same recorded image digest. The existing config makes this an ordinary
restart, not a first boot. Verify `--check ready` before routing traffic.

Deletion is a lifecycle operation owned by the control plane: stop traffic,
destroy the container, destroy the user's volume and snapshots, and revoke the
consumer credential. Provider backup and restore is the only ordinary-Fly MVP
recovery mechanism; there is no user recovery ceremony or reset promise.

## Executable contract

`scripts/container-contract.sh` builds on these instructions in CI. It boots
two containers with two volumes and two consumer secrets, writes through real
`/v1`, completes an MCP `initialize` and `creek.handshake` over `/mcp` on the
same TLS port with the same consumer token (#1962), restarts one, verifies
content and credential persistence, proves
cross-volume isolation, exercises missing-volume and missing-config refusals,
checks each health state, and scans image history, process arguments, logs, and
the vault corpus for the test credentials.
