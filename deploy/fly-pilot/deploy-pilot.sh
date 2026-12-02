#!/usr/bin/env bash
# Deploy the managed-vault Fly pilot by immutable image digest.
#
# Driven by .github/workflows/deploy-managed-vault-pilot.yml; every step of
# that workflow is one subcommand here so the logic is reviewable and the pure
# parts (check-diff, verify-pins, rollback-commands, redact) are testable
# offline by creek-tools/tests/test_fly_pilot_deploy_workflow.py.
#
# It reproduces the operator's manual upgrade exactly:
#   1. build each image from a clean checkout of a CI-green commit on main and
#      push it;
#   2. smoke the pushed image's contract version against the source tree;
#   3. snapshot every vault Machine and the controller Machine;
#   4. `fly machine update --image <digest> --skip-start` each vault Machine;
#   5. repin the controller's CREEK_PILOT_VAULT_IMAGE to the same digest;
#   6. snapshot again, prove only those fields moved, prove every vault image
#      equals the controller's pin, and check the controller's health.
#
# NEVER `fly deploy` the controller app: it replaces the controller Machine
# from a stale saved release config, which has caused an outage. Only
# `fly machine update` is used, and the workflow test asserts it.
#
# Snapshots are written with every Machine file `raw_value` (vault Machines
# carry per-allocation secrets inline) replaced by `raw_value_sha256`, before
# anything touches disk, so a secret never reaches the logs or the uploaded
# artifact while a changed secret still shows up in the diff.
#
# Configuration comes from the environment (defaults are the live pilot):
#   FLY_ORG, CONTROLLER_APP, VAULT_APP_PREFIX, REGISTRY_REPO, FLYCTL,
#   DRY_RUN (true prints each mutating command instead of running it).

set -euo pipefail

FLY_ORG="${FLY_ORG:-adepthood-managed-vault-pilot}"
CONTROLLER_APP="${CONTROLLER_APP:-adepthood-creek-pilot-1946695}"
VAULT_APP_PREFIX="${VAULT_APP_PREFIX:-creek-vault-}"
REGISTRY_REPO="${REGISTRY_REPO:-registry.fly.io/adepthood-creek-images-1946695}"
FLYCTL="${FLYCTL:-flyctl}"
DRY_RUN="${DRY_RUN:-false}"

readonly DIGEST_RE='^registry\.fly\.io/[a-z0-9][a-z0-9-]*@sha256:[0-9a-f]{64}$'
readonly MACHINE_ID_RE='^[0-9a-f]{8,32}$'
readonly BT=$'\x60'

die() {
  printf 'deploy-pilot: %s\n' "$*" >&2
  exit 1
}

log() {
  printf 'deploy-pilot: %s\n' "$*" >&2
}

require_digest() {
  [[ "$1" =~ $DIGEST_RE ]] || die "not an immutable registry.fly.io digest: '$1'"
}

require_machine_id() {
  [[ "$1" =~ $MACHINE_ID_RE ]] || die "not a Fly Machine id: '$1'"
}

# Run a mutating provider command, or only print it on a dry run. Output is
# captured privately and, on failure, echoed with any raw_value masked:
# `fly machine update` prints a config diff, and a vault config carries
# secrets inline.
mutate() {
  printf '+ %s\n' "$*" >&2
  if [[ "$DRY_RUN" == "true" ]]; then
    return 0
  fi
  local out status=0
  out="$(mktemp)"
  "$@" >"$out" 2>&1 || status=$?
  if [[ "$status" -ne 0 ]]; then
    sed -E 's/("?raw_value"?[[:space:]]*[:=][[:space:]]*)"[^"]*"/\1"<redacted>"/g' "$out" >&2
    rm -f "$out"
    die "command failed with status $status: $1 $2 $3"
  fi
  rm -f "$out"
}

# Replace every `raw_value` in a JSON document with the SHA-256 of its text.
redact() {
  python3 -I -c '
import hashlib
import json
import sys


def scrub(node):
    if isinstance(node, list):
        return [scrub(item) for item in node]
    if not isinstance(node, dict):
        return node
    clean = {}
    for key, value in node.items():
        if key == "raw_value":
            clean["raw_value_sha256"] = hashlib.sha256(
                json.dumps(value).encode("utf-8")
            ).hexdigest()
        else:
            clean[key] = scrub(value)
    return clean


json.dump(scrub(json.load(sys.stdin)), sys.stdout, indent=2, sort_keys=True)
sys.stdout.write("\n")
'
}

# --- 1. provenance -------------------------------------------------------

cmd_verify_ci() {
  local sha="$1" repo="$2" runs latest
  [[ "$sha" =~ ^[0-9a-f]{40}$ ]] || die "not a full commit sha: '$sha'"
  runs="$(gh run list --repo "$repo" --workflow ci.yml --commit "$sha" \
    --limit 50 --json databaseId,status,conclusion,createdAt,event)"
  latest="$(jq -c 'sort_by(.createdAt) | last // empty' <<<"$runs")"
  [[ -n "$latest" ]] || die "no CI/CD Pipeline run exists for $sha; refusing to deploy"
  if [[ "$(jq -r '.status + "/" + (.conclusion // "")' <<<"$latest")" != "completed/success" ]]; then
    die "the latest CI/CD Pipeline run for $sha is not a success: $latest"
  fi
  log "CI/CD Pipeline concluded success for $sha (run $(jq -r .databaseId <<<"$latest"))"
}

# Only a commit already on main may deploy: a feature branch, a tag off a
# branch, or a fork's commit is refused even when its CI is green. An older
# main commit is allowed (it rebuilds under a new digest; it is not a rollback).
cmd_verify_on_main() {
  local sha="$1" remote="${2:-origin}"
  [[ "$sha" =~ ^[0-9a-f]{40}$ ]] || die "not a full commit sha: '$sha'"
  git fetch --no-tags --quiet "$remote" "+refs/heads/main:refs/remotes/$remote/main" \
    || die "could not fetch main from $remote"
  git merge-base --is-ancestor "$sha" "refs/remotes/$remote/main" \
    || die "$sha is not on main; only a commit on main may deploy"
  log "$sha is on main"
}

cmd_source_contract() {
  local root="${1:-.}" version
  version="$(sed -nE 's/^CONTRACT_VERSION: Final\[str\] = "([^"]+)"$/\1/p' \
    "$root/creek-tools/creek_mcp/contract.py")"
  [[ -n "$version" ]] || die "could not read CONTRACT_VERSION from the source tree"
  printf '%s\n' "$version"
}

# --- 2. build and smoke --------------------------------------------------

cmd_build() {
  local dockerfile="$1" tag="$2" metadata digest
  [[ -f "$dockerfile" ]] || die "no such Dockerfile: $dockerfile"
  [[ "$tag" =~ ^[a-z]+-[0-9a-f]{8}$ ]] || die "unexpected image tag: '$tag'"
  [[ -z "$(git status --porcelain)" ]] || die "the checkout is not clean; refusing to build"
  metadata="$(mktemp)"
  docker buildx build --platform linux/amd64 --provenance=false --sbom=false \
    -f "$dockerfile" \
    --metadata-file "$metadata" \
    --output "type=image,name=$REGISTRY_REPO:$tag,push=true,oci-mediatypes=true,compression=gzip,force-compression=true" \
    . >&2
  digest="$(jq -r '."containerimage.digest" // empty' "$metadata")"
  rm -f "$metadata"
  [[ "$digest" =~ ^sha256:[0-9a-f]{64}$ ]] || die "buildx reported no manifest digest for $tag"
  local ref="$REGISTRY_REPO@$digest"
  require_digest "$ref"
  docker buildx imagetools inspect "$ref" >/dev/null \
    || die "the registry does not serve $ref"
  printf '%s\n' "$ref"
}

cmd_smoke() {
  local image="$1" expected="$2" actual
  require_digest "$image"
  actual="$(docker run --rm --pull always --network none --entrypoint python \
    -w /opt/creek/creek-tools "$image" \
    -c 'from creek_mcp.contract import CONTRACT_VERSION; print(CONTRACT_VERSION)')"
  [[ "$actual" == "$expected" ]] \
    || die "$image reports contract $actual but the source tree is $expected"
  log "$image reports contract $actual"
}

# --- 3. discovery and snapshots ------------------------------------------

machines_json() {
  "$FLYCTL" machine list -a "$1" --json | jq -c '. // []'
}

# Write one redacted snapshot of the controller and every vault app in the
# organization: {org, controller: {app, machines, volumes}, vaults: [...]}.
cmd_snapshot() {
  local out="$1" apps vault_apps controller app doc
  apps="$("$FLYCTL" apps list --org "$FLY_ORG" --json)"
  jq -e --arg app "$CONTROLLER_APP" \
    'any(.[]; (.Name // .name) == $app)' <<<"$apps" >/dev/null \
    || die "controller app $CONTROLLER_APP is not in organization $FLY_ORG"
  vault_apps="$(jq -r --arg prefix "$VAULT_APP_PREFIX" \
    '[.[] | (.Name // .name) | select(startswith($prefix))] | sort | .[]' <<<"$apps")"

  controller="$(jq -n --arg app "$CONTROLLER_APP" \
    --argjson machines "$(machines_json "$CONTROLLER_APP")" \
    --argjson volumes "$("$FLYCTL" volumes list -a "$CONTROLLER_APP" --json | jq -c '. // []')" \
    '{app: $app, machines: $machines, volumes: $volumes}')"
  doc="$(jq -n --arg org "$FLY_ORG" --argjson controller "$controller" \
    '{org: $org, controller: $controller, vaults: []}')"
  for app in $vault_apps; do
    [[ "$app" =~ ^[a-z0-9-]+$ ]] || die "unexpected vault app name: '$app'"
    doc="$(jq --arg app "$app" --argjson machines "$(machines_json "$app")" \
      '.vaults += [{app: $app, machines: $machines}]' <<<"$doc")"
  done
  redact <<<"$doc" >"$out"
  cmd_validate_snapshot "$out"
  log "snapshot: $(jq -r '"\(.vaults | length) vault app(s), \([.vaults[].machines[]] | length) vault Machine(s)"' "$out")"
}

# The controller must be exactly one Machine; zero vault Machines is legal.
cmd_validate_snapshot() {
  local snapshot="$1" count
  count="$(jq '.controller.machines | length' "$snapshot")"
  [[ "$count" == "1" ]] || die "controller $CONTROLLER_APP has $count Machines; expected exactly one"
  jq -e '.controller.machines[0].config.env.CREEK_PILOT_VAULT_IMAGE | type == "string"' \
    "$snapshot" >/dev/null || die "the controller Machine has no CREEK_PILOT_VAULT_IMAGE"
}

controller_id() {
  jq -r '.controller.machines[0].id' "$1"
}

# --- 4/5. mutations ------------------------------------------------------

cmd_update_vaults() {
  local snapshot="$1" image="$2" app id
  require_digest "$image"
  while read -r app id; do
    [[ -n "$app" ]] || continue
    require_machine_id "$id"
    mutate "$FLYCTL" machine update "$id" -a "$app" --image "$image" --skip-start --yes
  done < <(jq -r '.vaults[] | .app as $app | .machines[] | "\($app) \(.id)"' "$snapshot")
}

cmd_repin_controller() {
  local snapshot="$1" image="$2" id
  require_digest "$image"
  id="$(controller_id "$snapshot")"
  require_machine_id "$id"
  mutate "$FLYCTL" machine update "$id" -a "$CONTROLLER_APP" \
    --env "CREEK_PILOT_VAULT_IMAGE=$image" --yes
}

# The controller's state store may migrate under a new image, so take an
# on-demand snapshot of its /data volume first.
cmd_snapshot_controller_volume() {
  local snapshot="$1" id volume
  id="$(controller_id "$snapshot")"
  volume="$(jq -r --arg id "$id" \
    '[.controller.volumes[] | select((.attached_machine_id // .AttachedMachine.ID // "") == $id) | (.id // .ID)]
     | if length == 1 then .[0] else empty end' "$snapshot")"
  [[ "$volume" =~ ^vol_[0-9a-z]+$ ]] \
    || die "could not identify exactly one volume attached to controller Machine $id"
  mutate "$FLYCTL" volumes snapshots create "$volume" -a "$CONTROLLER_APP"
}

cmd_update_controller_image() {
  local snapshot="$1" image="$2" id
  require_digest "$image"
  id="$(controller_id "$snapshot")"
  require_machine_id "$id"
  mutate "$FLYCTL" machine update "$id" -a "$CONTROLLER_APP" --image "$image" \
    --env "CREEK_PILOT_CONTROL_IMAGE=$image" --yes
}

# --- 6. verification (pure: snapshot files in, verdict out) --------------

# Fail unless the only config fields that moved between two snapshots are the
# ones this deploy was meant to move. vault=true allows a vault Machine's
# `image` and the controller's env.CREEK_PILOT_VAULT_IMAGE; control=true allows
# the controller's `image` and env.CREEK_PILOT_CONTROL_IMAGE.
cmd_check_diff() {
  local before="$1" after="$2" vault="$3" control="$4" violations
  violations="$(jq -n -r --slurpfile before "$before" --slurpfile after "$after" \
    --argjson vault "$vault" --argjson control "$control" '
    def machines:
      ([.controller | .app as $app | .machines[]
         | {key: "controller \($app) \(.id)", value: {role: "controller", config: .config}}]
       + [.vaults[] | .app as $app | .machines[]
         | {key: "vault \($app) \(.id)", value: {role: "vault", config: .config}}])
      | from_entries;
    def leaves: [paths(type != "object" and type != "array")];
    def changed($a; $b):
      (($a | leaves) + ($b | leaves) | unique)
      | map(. as $p | select(($a | getpath($p)) != ($b | getpath($p))))
      | map(map(tostring) | join("."));
    def allowed($role):
      if $role == "vault" then (if $vault then ["image"] else [] end)
      else (if $vault then ["env.CREEK_PILOT_VAULT_IMAGE"] else [] end)
         + (if $control then ["image", "env.CREEK_PILOT_CONTROL_IMAGE"] else [] end)
      end;
    def allowed_paths($role): allowed($role) | map(split("."));
    ($before[0] | machines) as $b
    | ($after[0] | machines) as $a
    | ([$b | keys[]] - [$a | keys[]] | map("\(.): Machine disappeared"))
      + ([$a | keys[]] - [$b | keys[]] | map("\(.): Machine appeared"))
      + [$b | to_entries[] | select($a[.key] != null)
          | .key as $k | .value.role as $role
          | .value.config as $old | $a[$k].config as $new
          | (changed($old; $new) - allowed($role)) as $bad
          | if ($bad | length) > 0 then ($bad[] | "\($k): \(.) changed")
            elif ($old | delpaths(allowed_paths($role))) != ($new | delpaths(allowed_paths($role)))
            then "\($k): config structure changed"
            else empty end]
    | .[]')"
  if [[ -n "$violations" ]]; then
    printf '%s\n' "$violations" >&2
    die "unexpected Machine config drift between $before and $after (see above)"
  fi
  log "only the intended fields changed between the snapshots"
}

# Fail unless every vault Machine's image equals the controller's
# CREEK_PILOT_VAULT_IMAGE (a mismatch puts that vault behind a policy 503),
# and, when given, the pin and controller image equal the expected digests.
cmd_verify_pins() {
  local snapshot="$1" want_vault="${2:-}" want_control="${3:-}" pin problems
  pin="$(jq -r '.controller.machines[0].config.env.CREEK_PILOT_VAULT_IMAGE' "$snapshot")"
  problems="$(jq -r --arg pin "$pin" \
    '.vaults[] | .app as $app | .machines[] | select(.config.image != $pin)
     | "vault \($app) \(.id) runs \(.config.image) but the controller pins \($pin)"' "$snapshot")"
  if [[ -n "$want_vault" && "$pin" != "$want_vault" ]]; then
    problems+=$'\n'"the controller pins $pin, expected $want_vault"
  fi
  if [[ -n "$want_control" ]]; then
    local image env
    image="$(jq -r '.controller.machines[0].config.image' "$snapshot")"
    env="$(jq -r '.controller.machines[0].config.env.CREEK_PILOT_CONTROL_IMAGE // ""' "$snapshot")"
    [[ "$image" == "$want_control" ]] || problems+=$'\n'"the controller runs $image, expected $want_control"
    [[ "$env" == "$want_control" ]] || problems+=$'\n'"CREEK_PILOT_CONTROL_IMAGE is $env, expected $want_control"
  fi
  problems="$(sed '/^$/d' <<<"$problems")"
  if [[ -n "$problems" ]]; then
    printf '%s\n' "$problems" >&2
    return 1
  fi
  log "every vault Machine runs the controller's pinned image $pin"
}

cmd_health() {
  local url="$1" attempts="${2:-12}" delay="${3:-10}" code=""
  local i
  for ((i = 1; i <= attempts; i++)); do
    code="$(curl -sS -o /dev/null -w '%{http_code}' --max-time 10 "$url" || true)"
    if [[ "$code" == "204" ]]; then
      log "$url returned 204"
      return 0
    fi
    log "attempt $i/$attempts: $url returned '${code}'"
    if ((i < attempts)); then sleep "$delay"; fi
  done
  die "$url never returned 204 (last: '${code}')"
}

# Print the exact commands that restore the BEFORE snapshot.
cmd_rollback_commands() {
  local before="$1" control="${2:-false}"
  jq -r --arg ctl "$CONTROLLER_APP" --arg fly "fly" --argjson control "$control" '
    .controller.machines[0] as $c
    | ([.vaults[] | .app as $app | .machines[]
        | "\($fly) machine update \(.id) -a \($app) --image \(.config.image) --skip-start --yes"]
       + ["\($fly) machine update \($c.id) -a \($ctl) --env CREEK_PILOT_VAULT_IMAGE=\($c.config.env.CREEK_PILOT_VAULT_IMAGE) --yes"]
       + (if $control then
           ["\($fly) machine update \($c.id) -a \($ctl) --image \($c.config.image) --env CREEK_PILOT_CONTROL_IMAGE=\($c.config.env.CREEK_PILOT_CONTROL_IMAGE // "") --yes"]
         else [] end))
    | .[]' "$before"
}

# One markdown bullet whose value renders as code.
md_item() {
  printf -- '- %s: %s%s%s\n' "$1" "$BT" "$2" "$BT"
}

# Append the deploy record to the job summary (or stdout).
cmd_summary() {
  local before="$1" after="$2" vault_image="${3:-}" control_image="${4:-}" control="${5:-false}"
  local pin='.controller.machines[0].config.env.CREEK_PILOT_VAULT_IMAGE'
  local fence="$BT$BT$BT"
  {
    printf '## Managed-vault pilot deploy\n\n'
    md_item "dry run" "$DRY_RUN"
    if [[ -f "$before" ]]; then
      md_item "old vault pin" "$(jq -r "$pin" "$before")"
      md_item "old controller image" "$(jq -r '.controller.machines[0].config.image' "$before")"
    fi
    [[ -z "$vault_image" ]] || md_item "new vault image" "$vault_image"
    [[ -z "$control_image" ]] || md_item "new controller image" "$control_image"
    [[ ! -f "$after" ]] || md_item "vault pin now" "$(jq -r "$pin" "$after")"
    if [[ -f "$before" ]]; then
      printf '\n### Rollback\n\n'
      printf 'Run these from a laptop with an org token. They are Machine updates\n'
      printf 'only: never redeploy the controller app.\n\n%ssh\n' "$fence"
      cmd_rollback_commands "$before" "$control"
      printf '%s\n' "$fence"
      if [[ "$control" == "true" ]]; then
        printf '\nIf the controller state store migrated, restore /data from the\n'
        printf 'on-demand volume snapshot taken before the update\n'
        printf '(fly volumes snapshots list <vol-id> -a %s).\n' "$CONTROLLER_APP"
      fi
    fi
  } >>"${GITHUB_STEP_SUMMARY:-/dev/stdout}"
}

main() {
  local command="${1:-}"
  [[ -n "$command" ]] || die "usage: deploy-pilot.sh <subcommand> [args...]"
  shift
  case "$command" in
    verify-ci) cmd_verify_ci "$@" ;;
    verify-on-main) cmd_verify_on_main "$@" ;;
    source-contract) cmd_source_contract "$@" ;;
    build) cmd_build "$@" ;;
    smoke) cmd_smoke "$@" ;;
    snapshot) cmd_snapshot "$@" ;;
    validate-snapshot) cmd_validate_snapshot "$@" ;;
    update-vaults) cmd_update_vaults "$@" ;;
    repin-controller) cmd_repin_controller "$@" ;;
    snapshot-controller-volume) cmd_snapshot_controller_volume "$@" ;;
    update-controller-image) cmd_update_controller_image "$@" ;;
    check-diff) cmd_check_diff "$@" ;;
    verify-pins) cmd_verify_pins "$@" ;;
    health) cmd_health "$@" ;;
    rollback-commands) cmd_rollback_commands "$@" ;;
    summary) cmd_summary "$@" ;;
    redact) redact ;;
    *) die "unknown subcommand: $command" ;;
  esac
}

main "$@"
