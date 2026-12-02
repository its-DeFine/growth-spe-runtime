#!/bin/sh
set -eu
cd "$(dirname "$0")/.."
umask 077
exec uv run --frozen python -m spe_runtime.v2.live_cycle --config "${SPE_RUNTIME_CONFIG:-deploy/local-live/runtime.json}" "$@"
