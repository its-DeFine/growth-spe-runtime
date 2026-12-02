# Source and model adapters

## Public sources

The live runner uses a catalog of public endpoints. The collector checks the
source policy, saves a bounded snapshot and reuses it on retry for the same
operation. A snapshot records the source, retrieval time and coverage. A
missing item does not delete a previous record. For a designated optional
editorial feed, HTTP 403 records a coverage gap for that cycle.
[Source catalog](../src/spe_runtime/source_catalog.py) · [Public collector](../src/spe_runtime/public_sources.py)

For Discord, `discord_request` constructs parameters for a bot message-list
request, and `retry_delay` interprets rate-limit responses. These helpers
return data to a caller. This package includes no Discord collector or bot
login. [Source helpers](../src/spe_runtime/sources.py)

## Permitted exports

`load_export(path, policy, now)` accepts a JSON object with exactly
`schema_version: 1` and `records`. A separate trusted policy controls ingest,
model processing, publication and training. Each record needs a matching
source ID, a stable record ID and a nonnegative integer version cursor.
Deletions require explicit tombstones. Up to 1,000 records and 2,000,000
input bytes are accepted. [Synthetic export](../examples/export.fixture.json) ·
[Export validation](../src/spe_runtime/sources.py)

## Run a synthetic export to private review

Start a local Temporal development server as shown in the
[Temporal demo](OVERVIEW.md#run-the-temporal-demo-locally). In another
terminal at the repository root, sync the dependencies and run the commands
below. The example creates a fresh permission for the bundled synthetic
records. The checked-in example grant has a historical expiry. Use an
authorized, current grant for any real source.

```sh
uv sync --locked
work_dir=$(mktemp -d)
uv run --locked python - "$work_dir/grant.json" <<'PY'
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
import sys

grant = json.loads(Path("examples/grant.fixture.json").read_text())
assert grant["source_id"] == "synthetic-export"
grant["expires_at"] = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
Path(sys.argv[1]).write_text(json.dumps(grant))
PY
SPE_TEMPORAL_ADDRESS=127.0.0.1:7233 uv run --locked python -m spe_runtime.host \
  --grant "$work_dir/grant.json" --context examples/context.fixture.json \
  --export examples/export.fixture.json --state-dir "$work_dir/state" \
  --output-dir "$work_dir/report"
```

The command prints the status and artifact digest. Open
`$work_dir/report/report.html` for the draft and
`$work_dir/report/manifest.json` for the pending review. Repeat the final
command with the same inputs and state directory to reopen the workflow. A changed
export or grant needs a new operation ID. The manifest records local draft
status and any missing external receipt linkage. [Export host](../src/spe_runtime/host.py)

## Model calls

The native worker uses per-role provider routes and records reservations,
measured usage and saved replies in its ledger. The synthetic export above
makes no model call. See the [native worker guide](TEMPORAL-NEXT.md#switch-models-and-cap-spend)
for supported routes, budgets and recovery.
