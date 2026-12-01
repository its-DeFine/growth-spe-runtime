#!/bin/sh
# Owner review of the newest waiting stage, in two steps:
#   scripts/review.sh           show what is waiting: opens the report, prints the summary and reviewer findings
#   scripts/review.sh items     open a local page: tick the items to keep, comment on the rest, sign once
#   scripts/review.sh approve   sign and submit an approval of everything (or: reject)
set -eu
cd "$(dirname "$0")/.."
if [ "$(id -u)" = "0" ]; then echo "Run this without sudo: your signing key belongs to your own user."; exit 1; fi
DECISION="${1:-show}"
if [ "$DECISION" = items ]; then
  shift
  exec uv run --frozen python -m spe_runtime.v2.review_form "$@"
fi
case "$DECISION" in show|approve|reject) ;; *) echo "usage: scripts/review.sh [items [--cli] | approve | reject]"; exit 1;; esac
PENDING="$(ls -t deploy/local-live/state/reports/*/pending-review.json 2>/dev/null | head -1)"
[ -n "$PENDING" ] || { echo "Nothing is waiting for review."; exit 1; }
read_field() { uv run --frozen python -c "import json,sys;print(json.load(open(sys.argv[1]))[sys.argv[2]])" "$PENDING" "$1"; }
[ "$(read_field status)" = "awaiting_review" ] || { echo "The newest stage is not awaiting review."; exit 1; }
ADMISSION="$(read_field admission)"; RUN="$(read_field run)"
REPORT="$(dirname "$PENDING")/report.html"
echo "Report: $REPORT"
command -v open >/dev/null && open "$REPORT" || true
echo ""
echo "What you are deciding: approve makes this draft the official fact-book edition."
echo "The next cycle builds on it as true, until a fact expires or is corrected. Reject keeps the previous edition."
echo ""
echo "Summary:"
uv run --frozen python - "$(dirname "$PENDING")/stages.json" <<'PY'
import json, sys
from spe_runtime.v2.run_report import sections_for
title, items, _ = sections_for(json.load(open(sys.argv[1])))[0]
for item in items:
    print("  " + (item if isinstance(item, str) else item[0]))
PY
echo ""
echo "Reviewer agent findings:"
uv run --frozen python - "$PENDING" <<'PY'
import ast, json, sys
data = json.load(open(sys.argv[1]))
findings = data.get("reviewer_findings") or []
if isinstance(findings, str):
    try:
        findings = ast.literal_eval(findings)
    except Exception:
        findings = [findings]
for f in findings:
    if isinstance(f, dict):
        print(f"  - [{f.get('severity') or f.get('kind') or 'note'}] {f.get('detail') or f}")
    else:
        print(f"  - {f}")
if not findings:
    print("  (none)")
PY
echo ""
if [ "$DECISION" = "show" ]; then
  echo "Nothing was signed. When you have read the report:"
  echo "  scripts/review.sh items     tick the items to keep and comment on the rest (opens a local page)"
  echo "  scripts/review.sh approve   make this whole draft official; the next stage starts"
  echo "  scripts/review.sh reject    drop this draft; the previous approved version stays"
  echo "If you do neither, the run simply keeps waiting."
  exit 0
fi
OUT="deploy/local-live/state/signed-$(date +%Y%m%dT%H%M%S)-$DECISION.json"
uv run --frozen python -m spe_runtime.v2.live_review --config deploy/local-live/active.json \
  --pending "$PENDING" --issuer owner --key-id owner-local-1 --decision "$DECISION" \
  --out "$OUT" --sign-with scripts/sign_local.sh
uv run --frozen spe-temporal --config deploy/local-live/active.json review "$ADMISSION" "$RUN" "$DECISION" "$OUT"
