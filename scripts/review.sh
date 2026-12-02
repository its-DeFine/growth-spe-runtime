#!/bin/sh
# Review the current cycle. The qualified worker verifies the exact signed decision.
set -eu
cd "$(dirname "$0")/.."
if [ "$(id -u)" = "0" ]; then echo "Run this without sudo."; exit 1; fi
action="${1:-show}"
if [ "$#" -gt 0 ]; then shift; fi
case "$action" in
  discover)
    scripts/run_live_cycle.sh --discover-sources "$@"
    exec uv run --frozen python -m spe_runtime.v2.claim_preview preview --open-section discovery "$@" ;;
  sign-note) exec uv run --frozen python -m spe_runtime.v2.notebook_premise "$@" ;;
  guest) exec uv run --frozen python -m spe_runtime.v2.owner_review --open --config deploy/local-live/artifact-click.json "$@" ;;
  artifact)
    exec uv run --frozen python -m spe_runtime.v2.review_continue --artifact-click \
      --config deploy/local-live/runtime.json --signing-config deploy/local-live/artifact-click.json "$@" ;;
  continue) exec uv run --frozen python -m spe_runtime.v2.review_continue "$@" ;;
  show|items|preview) exec uv run --frozen python -m spe_runtime.v2.claim_preview "$action" "$@" ;;
  approve|reject) ;; *) echo "usage: scripts/review.sh [show|items|preview|discover|sign-note|guest|artifact|continue|approve|reject] [options]"; exit 1;; esac
exec uv run --frozen python -m spe_runtime.v2.review_form --action "$action" "$@"
