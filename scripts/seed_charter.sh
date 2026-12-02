#!/bin/sh
set -eu
cd "$(dirname "$0")/.."
exec uv run --frozen python - "$@" <<'PY'
import json
import sys
from pathlib import Path
from spe_runtime.v2.truth_cli import main

charter = json.loads(Path("deploy/local-live/charter.example.json").read_text())
args = sys.argv[1:]
for goal in charter["goals"]:
    main([*args, "goal", "add", goal["words"], "--measure", goal["success_measure"], "--id", goal["id"]])
main([*args, "priority", *charter["priority"]])
for rule in charter["red_lines"]:
    main([*args, "redline", "add", rule["words"], "--check", rule["check"], "--id", rule["id"]])
PY
