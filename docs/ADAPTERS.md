# Adapter increment — 2026-11-15

This is implementation, not live-source/host acceptance. Base `42c1b1f` and its 20 tests
remain retained. All added integration tests use synthetic data and HTTPX MockTransport.

## Official Discord bot transport

`DiscordHTTP` issues a real HTTPX streaming GET to the fixed
`https://discord.com/api/v10/channels/{channel_id}/messages` endpoint. It sends Bot auth
only, disables redirects, caps bytes, sets timeouts, and keeps credentials/provider error
bodies out of persisted state. Supply the host's already approved client and bot credential
in memory; no credentials were loaded or requests to Discord messages made in this slice.

`DiscordCollector.step(scan, scope, policy, limit)` performs at most one page request.
Its durable `source_scans` journal binds scan name to adapter version, reviewed grant,
guild/channel, fixed exclusive retention bounds and page size. It walks `before=min(ids)`
until the boundary/short page; opening a later window provides incremental new-message
collection. The normalized page is staged **before** store ingestion, then applied under
a stable page operation ID. Restart after ingestion but before cursor commit replays the
staged page, not a new network response. No missing-message inference or writes to Discord.

**Important API boundary:** `before` and `after` cannot be combined. A final page can contain
messages older than `after_id`. Scope separately requires
`boundary_page_access_confirmed=True`; the host must have read permission for the returned
page, not just retained messages. Older records are discarded before persistence. If the
source permission excludes those reads, use a scoped permitted export, not this transport.

Creation/edit ISO timestamps provide per-record microsecond versions; message snowflakes
provide pagination only. Reconciliation windows pick up edits; trusted export tombstones
with a strictly newer version delete records. Old overlap cannot resurrect a newer deletion.
Same-version divergent content quarantines the page without advancing the scan. Every
change uses the existing store's conservative review invalidation. Canonical UTC timestamps
avoid conflicting versions caused only by alternative timezone spellings.

401/403 persist an access-denied stop (subsequent calls do not re-request); redirects/404 never become deletions; 429 and transport/5xx failures persist
next-at and a conservative bot-wide pause across the same store. Five failures stop for host
review. No sleep/retry loop or scheduler is introduced. One caller must serialize all uses
of the same bot/store (existing host lock/ownership); sharing this bot across separate stores
would require shared rate-limit coordination and is **not** qualified here. Gateway
MESSAGE_UPDATE/DELETE streaming and attachment/thread discovery are not implemented.
Empty content is not proof of access or of an empty message; host confirmation of content
intent/access remains mandatory. Attachments/authors are not retained or fetched.

## Permitted exports

`load_export(path, policy, now)` accepts a bounded JSON envelope with exactly
`schema_version: 1` and `records`. It rejects embedded policy/grant claims, string booleans,
future observations, mixed sources and oversized input. The separate trusted policy supplies
access, model, publication and training permissions. No exporter or user-account scraper is
assumed. See `examples/*.fixture.json` for the **synthetic** contract.

Producers must supply stable record IDs and monotonically increasing record-version cursors,
including explicit tombstones. For a source shared with the REST adapter use the same UTC
microsecond version domain, or keep separate source IDs; do not mix message IDs and edit
versions. Empty exports/absent IDs do not delete existing records.

## Model boundary (no provider executor)

`prepare_request` checks current ingest/model permissions, input size and grant revision,
then returns an explicit untrusted-evidence field plus JSON Schema. The host reserves its
worst-case tokens/currency using the existing budget ledger before any provider call.
`validate_response` uses strict Pydantic schemas, bounded exact quotes, evidence revision
binding, known source IDs and trusted provider usage. It rejects invented citations/quotes,
unknown fields (including approval instructions), stale input and usage above reservation.
URLs come from the original normalized evidence, never model output. Duplicated extracts
are removed deterministically. Output remains attributed claims needing human review,
not established facts or reference answers. This boundary is callable and tested but is
**not wired into the graph baseline**; provider choice, metering, uncertain-call recovery,
quality evaluation and native runtime executor remain engineering work. No model calls.

## Single-host export-to-review command

```sh
LANGSMITH_TRACING=false LANGCHAIN_TRACING_V2=false uv run python -m spe_runtime.host \
  --grant examples/grant.fixture.json --context examples/context.fixture.json \
  --export examples/export.fixture.json --state-dir .runtime/export-canary \
  --output-dir .runtime/export-canary-output
```

This invokes the actual reporting graph and checkpoint/review interrupt. It does not
accept approvals. Local command stdout contains status/hash only; private report JSON,
escaped HTML and review manifest are written atomically with mode 0600. State/output
parent directories are created mode 0700. Run under a private service account/umask; do
not provide public/shared directories or untrusted grant/context files.

`flock` refuses overlapping writers. A durable input fingerprint rejects operation reuse
with different data/grants/context; retries reopen the same LangGraph thread and do not
re-ingest or regenerate dataset observations. Source corrections need a new operation.
The trusted host must obtain actual task/revision receipts and keep one stable operation
per input/due slot. Thread hashes are local identities, **not** fabricated native run IDs.
The manifest explicitly reports missing native attempt linkage and external dataset delivery.

This closes the local one-shot command path, not production database/HA/backups, native
review resolution, approved live source ingestion, remote dataset transport or cron acceptance.
