#!/usr/bin/env bash
# scripts/bench.sh - Run the model-capacity harness (python -m creek_mcp.bench).
# Usage: ./scripts/bench.sh reflect [--mode fake|live] [--provider ollama|pool]
#            --out REPORT.json [...]
#        ./scripts/bench.sh cost --price-file PRICES.json --out COST.json [...]
#        ./scripts/bench.sh cost --price-file PRICES.json \
#            --metered-model MODEL_ID --token-report REPORT.json \
#            [--metered-currency USD|EUR] [--monthly-cap N] \
#            [--tokens-spent-input N] [--tokens-spent-output N] --out COST.json
#        ./scripts/bench.sh eval --models MODEL[,MODEL...] [--mode fake|live] \
#            [--judge hermetic|routed] [--seed N] [--entries N] --out EVAL.json
#        ./scripts/bench.sh sorting --vault VAULT --labels LABELS.json \
#            [--local MODEL] [--claude MODEL] [--jev] \
#            [--send-published-posts] --out ANSWERS.json
#        ./scripts/bench.sh pipeline --fragments N [--dims D] \
#            [--shape spread|bunched] [--words W] [--duty F] \
#            [--stage-cpu-limit S] [--envelope] --out REPORT.json
#        ./scripts/bench.sh --help
#
# Hermetic by default (--mode fake), for both providers: --provider pool runs
# the shared confidential inference pool's client against an in-process fake
# pool, so no vendor is contacted and nothing is billed (ADR-0016 Decision 4,
# issue #1892). A live run drives an operator-supplied Ollama or pool and must
# be reproducible from its report, so this wrapper injects the checkout's
# commit as --git-sha when a live `reflect` run did not pass one.
# `cost` with --metered-model prices ADR-0016's per-token pool instead of a Fly
# Machine-month, from the *measured* token block in a benchmark report. Only a
# `provider_reported` basis is citable: a fake run's byte bound and an absent
# measurement are refused (exit 2) rather than estimated (#1897).
# `eval` ranks models on the voice-fidelity eval (#1989); fake/hermetic by
# default, and a provider is reached only with --mode live or --judge routed
# plus named credentials.
# `sorting` asks models for the phase and dosage of your published posts and
# counts how often each agrees with you (#2666). It sends nothing to a cloud
# model without --send-published-posts.
# `pipeline` measures CPU and peak memory per classify/link stage over a
# synthetic vault, each stage in a fresh process, with fake models (#2205);
# like a live run, its report must name the commit it measured, so the
# checkout's sha is injected here too when one is available.
# Exit codes are the harness's own: 0 ok, 2 refused, 1 failed (issue #1850),
# 3 a `pipeline --envelope` run outside the envelope (#2205).
# See docs/bench.md.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(dirname "$SCRIPT_DIR")"

# shellcheck source-path=SCRIPTDIR
# shellcheck source=_lib.sh
source "$SCRIPT_DIR/_lib.sh"

cd "$PROJECT_ROOT"
creek_require_python_toolchain pydantic || exit 2

args=("$@")
is_live_reflect=false
is_pipeline=false
has_git_sha=false
if [[ "${1:-}" == "pipeline" ]]; then
    is_pipeline=true
fi
if [[ "${1:-}" == "reflect" ]] || $is_pipeline; then
    for ((i = 1; i < ${#args[@]}; i++)); do
        case "${args[$i]}" in
            --git-sha|--git-sha=*) has_git_sha=true ;;
            --mode=live) is_live_reflect=true ;;
            --mode)
                if [[ "${args[$((i + 1))]:-}" == "live" ]]; then
                    is_live_reflect=true
                fi
                ;;
        esac
    done
fi

if $is_live_reflect && ! $has_git_sha; then
    if ! sha="$(git rev-parse HEAD)"; then
        echo "refused: --git-sha is required for --mode live (not a git checkout)" >&2
        exit 2
    fi
    args+=(--git-sha "$sha")
fi

# A pipeline report outside a checkout simply records no sha.
if $is_pipeline && ! $has_git_sha; then
    if sha="$(git rev-parse HEAD 2>/dev/null)"; then
        args+=(--git-sha "$sha")
    fi
fi

exec python -m creek_mcp.bench "${args[@]}"
