#!/bin/sh
set -eu
cd "$(dirname "$0")/.."
export UV_OFFLINE=1
exec uv run --frozen python scripts/truth_demo.py "$@"
