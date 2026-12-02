# Native Temporal worker

The `spe-temporal` command runs Knowledge, Opportunity and Plan from pinned
inputs. Start one admitted stage at a time. A shared cycle ID groups their
private reports. For the runner that connects the three stages and presents
the selection forms, use the [private cycle guide](LIVE-RUN.md).

## Install and verify

- Run `uv sync --locked` and `uv run --locked pytest -ra` from the repository
  root. The published suite is in `tests_temporal/`. Install the Temporal CLI
  on your PATH to run the local-server tests. The CI workflow pins the CLI version.
- Public CI also supplies a disposable Phoenix service for the two native
  grading tests. On a local run, those tests skip when their endpoint variables
  are unset.
  [CI service setup and environment](../.github/workflows/ci.yml)
- Ten additional B2 lab cases need the original external recordings. When
  absent, pytest reports three collection skips and one report-test skip.
  Public CI fails on any other skip. To run these cases, point `SPE_AB_SHARED`
  to the B2 directory containing the recorded replies and inputs. Set
  `SPE_AB_TEMPORAL` to the CLI binary if needed. Supply the original S11 and
  V2 files in `tests/fixtures/`. For the recovery case, supply Git commit
  `73bde03` or set `SPE_AB_BASELINE_ARCHIVE` to a trusted Git archive of
  that commit's worker, source and contract fixture. The test checks its
  embedded commit ID.
- The [replay archive](../tests_temporal/fixtures/b2-histories.tar.gz) ships
  with this checkout. The [SDK replay test](../tests_temporal/test_b2_replay.py)
  replays its 26 flat workflows and a parent with three children using synthetic
  inputs, decisions and model replies.

## Bind a private run

1. Place an owned, mode-`0700` state directory on a retained **local** volume.
   Seed `content/` with the content addressed by each admitted pin, and
   `inbox-snapshots/` with an operator-inbox snapshot produced by
   `OfflineKnowledgeInbox.admit` for a Knowledge run.
2. Build an admission using the corresponding schema in
   `spe_runtime.v2.qualified_worker`: `KnowledgeAdmission`,
   `OpportunityAdmission` or `PlanAdmission`. These inputs come from the
   authorized source export and previous approved records, not from model
   output or test scripts. For Knowledge, select the last approved edition as
   the parent (or the trusted genesis edition for the first run). For Plan,
   pass the reviewed opportunity and its content-addressed recommendation
   evidence. The plan sink is always off. For a combined report, set the same
   `cycle_id` on all three admissions and keep the same namespace, task,
   revision, coordination ID and release pin. Use a fresh cycle ID for a new
   cycle. Each stage still has its own admitted inputs, workflow and review.
   Prepare each downstream admission from the previous reviewed result; the
   cycle ID groups reports, not approvals or scheduling.
3. Save the exact admission JSON as `admissions/<sha256>.json` under the state
   directory. Put its SHA-256 digest in the `admissions` array. The runtime
   checks the bytes, binds the workflow ID to its task, revision and operation,
   and retains the configuration pin on first start. Do not remove pending
   admissions from config until those runs close.
4. Copy `deploy/temporal-next.example.json` outside the repository. Set the
   dedicated Temporal namespace, queue, server and trusted public approval key
   files. Provision authorization for the dedicated namespace on the Temporal
   server. Only the worker and authorized submitters should have access. Provide
   a client certificate/key file reference for mTLS or an API-key reference
   with TLS, never both. For the local development server only, `local-dev` accepts plaintext on literal IPv4 loopback.
5. Keep the current issuer registry and revocation snapshot in an
   operator-owned directory. Only Ed25519 public keys are accepted here. The
   worker reopens the registry and revocations during work. Signing happens
   outside SPE. Never copy a signer’s private key into SPE state or config.

```sh
uv run --frozen spe-temporal --config /private/runtime.json check
uv run --frozen spe-temporal --config /private/runtime.json serve
uv run --frozen spe-temporal --config /private/runtime.json start ADMISSION_SHA256
uv run --frozen spe-temporal --config /private/runtime.json review ADMISSION_SHA256 RUN_ID approve /private/signed-review.json
```

`check` validates without a server or model connection. `review` submits a
signed envelope; its success is transport delivery, not approval. The worker
verifies the key, audience, binding, time window and revocations and records
the disposition. With a cycle ID, `start` prints the private report directory
to stderr. Each stage updates the same `report.html` and `report.md` at pending
review and at completion. The directory cannot be reused by a different
operation for the same cycle stage. Without a cycle ID, the report remains
under `reports/<run-key>/` (the run key is the SHA-256 of canonical JSON for
`"<workflow-id>/<run-id>"`). Configure the Temporal UI and Phoenix project bases for links. When a trace
base is configured, send traces only to an approved private OTLP endpoint;
trace export is off in the example. A trace link is not proof of export.

## Switch models and cap spend

Change the provider ID in a role’s `primary` slot; no code change is needed.
Roles are those defined in the model port: `desk_analyst`, `reviewer`,
`buyer_scout`, `capability_scout`, `market_transfer_scout`, and the other
specific model nodes. An explicit `fallback` slot is used only if a workflow
asks for it; the router never silently changes providers on failure. Drain
active runs before changing the routed models, caps or live setting; recovery
requires the same pinned values. Keep `live_models: false` until the owner
separately authorizes a live run. The published tests use synthetic replies.

- Codex and Claude use their provisioned local subscription login. Only the
  required user/config launch environment is inherited; no API credential is
  put in the command or request logs. Use a dedicated, minimally privileged OS
  account. The CLIs report actual usage; their configured bounds are admission
  allowances, not a provider-side hard output cap.
- OpenAI and Anthropic API routes use fixed HTTPS endpoints. A compatible route
  resolves its endpoint from an environment name and uses HTTPS, or HTTP to a
  loopback address. A compatible deployment must support JSON chat responses
  and report token counts. Credentials are environment names, not values.
- Each known-price route needs input/output prices in one currency, a pinned
  price source, and matching per-stage and monthly amounts. Other routes use
  per-stage and monthly token limits. The worker checks the full next-call
  allowance before sending. The month is UTC and is shared by the same state
  holder across roles and runs. The ledger retains measured overruns and
  uncertain calls. For an enrolled subscription edition, an authorized decision
  can accept an existing measured reply when only the output limit was exceeded
  and total usage fits the original reservation. This reuses the saved reply.
  [Edition budget](../src/spe_runtime/v2/edition_budget.py)

## Recover without resending

Stop the writer before taking a cold backup or restoring. Retain the **whole**
state directory (including SQLite journals/WAL, pinned data, inbox snapshots
and private reports), not just HTML, and keep it paired with the same Temporal
namespace/history. Use one worker and one filesystem that supports SQLite and
POSIX locking. Do not copy a live SQLite file, start a second worker on another
host, or automatically clear a usage reservation. Test a restore before trusting
it with real data.

A retry reuses committed Activity outputs, approval consumption and model
replies. If the worker stopped after a provider reservation but before saving
its reply or usable usage, new calls stop, including across a month boundary.
The original reservation remains held. An operator can authorize one separate
replacement for an eligible research call. A bounded supervisor can approve
eligible requests within standing operator limits. Preserve the original row
and its unknown usage. [Provider ledger](../src/spe_runtime/v2/provider_ledger.py) ·
[Scoped recovery](../src/spe_runtime/v2/capability_recovery.py)

Store the state, Temporal history (which can include signed envelopes) and
Phoenix traces privately. Use a short deployment-specific retention period
approved for the source data; support a paired backup and secure deletion
policy before admitting real data. The recovery procedure above assumes one state holder.
