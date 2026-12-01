# W1 → W2 private offline contract, v1

**Implemented here: an executable boundary and synthetic replay. Not deployed.**
The chief agent independently reviews this change. The fixture's `synthetic:chief` is a test
identity, not the chief agent's acceptance or an authenticated production approval.

## Scope and baseline

Source: own-private `owner-handoffs/livepeer-two-workloads-20261123/Owner-brief.md`
(full 381 lines) and adjacent `Workflow-atlas.pdf` (all ten pages, especially 1,
4, 5 and 9). The owner's 23 November Knowledge-only lookup policy governs.

Baseline `ab2c5e5` is unchanged: `public_host.validate_upstream` accepts a pinned
`awaiting_review` intelligence draft; `CombinedRuntime.build_combined` is
validate → discover → design → review. Today's host does **not** enforce this
new reviewed-world-edition gate. Daily/72-hour scheduling is untouched.
The prior 15 offline attempts and independent 9/15, 10/15, 11/15 scores remain
preserved, not rerun and not proof of adoption.

New code reuses `Store`'s SQLite/WAL, canonical JSON and content hashes, with
separate `contract_*` tables in a separate fixture database. It changes no
baseline source files or live state. It is a deterministic contract prototype,
not an agent team, model evaluation, new service or network adapter.

## Four exact inputs

| W2 input | Binding and rejection |
|---|---|
| W1 reviewed world state | Immutable SHA-256 edition, parent edition, as-of/expiry, scoped claim status/value, evidence content hash, locator, source revision, origin, published/learned dates. Must exist in this ledger's Chief-reviewed edition table and be current when new work executes. A stored draft is insufficient. |
| Growth mandate/questions | Exact dated goal and open questions in the candidate's content-addressed bundle. |
| Incentive registry | Exact dated rules, eligibility and explicit verified/unknown/unavailable funding status. Unknown amount must be null; verified amount needs a matching evidence locator. This validates structure, not financial authorization or economic truth. |
| Prior candidate outcomes | Exact dated previous ideas/outcomes and revisit triggers, included in the same bundle. |

The bundle envelope also pins task/revision, operation ID, contract version and
cutoff. Mandate/registry/outcomes carry explicit IDs/revisions plus separate
SHA-256 pins; mutations without matching pins are rejected. Candidate versions
are explicit. Original context and superseded bindings remain in history.

Candidate identity cannot be reused with different initial inputs. Old bindings
and all raw evidence remain content-addressed, even after supersession. New
returns cannot introduce evidence learned after their cutoff. Registry and
other inputs are checked again when resuming; expiry is not silently extended.

## Actual actors and minimum path

The replay runs functions, not autonomous agents:

1. **Knowledge** supplies an edition; the **synthetic Chief** accepts its exact
   digest. `seed` records the reviewed edition. A production signer is absent.
2. **Opportunities** binds all four inputs with `open_candidate`. It can frame a
   gap, hypothesis or test. `factual_lookup` always raises `PermissionError`.
   There is no HTTP/model/client injection or lookup implementation in this
   boundary. This is an API restriction, not an OS sandbox against arbitrary
   Python code outside it.
3. `gap` persists candidate, original bundle/edition, affected claim,
   discriminator, resume condition, revisit trigger and Knowledge owner.
   A deterministic route assigns livepeer, technology or markets from the
   claim's domain. The candidate alone becomes paused. A unique question key
   prevents repeated unanswered questions from creating work.
4. **Knowledge desk** returns original evidence and a resolved/unknown answer
   through `knowledge_return(actor='Knowledge')`. Other actors, unassigned
   desks, wrong questions and stale parent editions are refused. Role strings
   are synthetic capability checks, **not** a production identity boundary.
5. **Chief** accepts the exact answer + successor edition digest. `review_answer`
   requires current parent, timestamps and an edition containing that answer.
   A late desk return must be re-reviewed against the current head, not inserted
   into an old edition. Repeated review ID/content cannot advance twice.
6. `resume` joins the exact registered review to the waiting candidate. It
   revalidates age/current edition and all other inputs. All dependent claims
   must be supported before reevaluation. An unsettled second claim keeps the
   candidate paused; it does not execute. A resolved negative answer can cause
   a **park expansion** result, not permission to proceed commercially.
7. An explicit unknown rebinds the candidate, saves the unknown outcome and
   revisit trigger, and parks it with **zero reevaluations**. Identical gap
   submission does not requeue it. An independent candidate with adequate
   evidence can run while other candidates are paused.

## Persistence and once semantics

`BEGIN IMMEDIATE` serializes candidate writes. Content-addressed objects preserve
initial and later editions/bundles. `contract_reviews` keys review IDs;
`contract_results` keys the candidate's gap (not a transport attempt ID).
Candidate binding/state/run count, computed result and history commit in the
**same SQLite transaction**. An abrupt exit before commit rolls them all back.
After commit, a repeated request returns the existing receipt with
`executed=false`; it does not compute again, even after a process restart.
Two concurrent delivery connections yield one execution and one receipt replay.

This guarantees one committed **local deterministic reevaluation per gap**, not
exactly-once external work. No external side effect occurs in the transaction.
Historical receipt readback may name an older edition; it is not fresh execution
or a new claim that the old edition is current.

## Synthetic output inspected

`examples/workload-contract.json` contains only invented observations:

- E1: caption summary says two repeat jobs were buyer-paid, but has no
  settlement detail. Claim remains **disputed**. Funding is **unknown**.
  A separately supported documented-interface claim allows the no-incentive
  candidate to produce a private test design; no demand or deployment inferred.
- E2: Knowledge's corrected ledger covers the complete toy cohort: both jobs
  used credits, zero unsubsidized repeat. Chief fixture accepts the correction.
  Captions rebinds from E1 to E2 and reevaluates once: **park expansion**; revisit
  on unsubsidized repeat and an adequate benchmark. E1 and its dissent survive.
- E3: funding recheck is explicitly inconclusive. Chief fixture accepts unknown.
  Funded-tool binds E3 and remains parked, with a program-owner balance trigger.
  Registry amount remains null, not projected yield or principal.
- Partial-coverage branch: only one of two jobs has a settlement row. The
  reviewed answer is explicitly unknown, so captions remains parked with zero
  reevaluations and a complete-cohort evidence trigger. It never infers zero
  paid repeat from a missing row. The independent candidate still runs once.
- A third process repeats both deliveries in each branch. Entire persisted snapshot remains
  identical: captions count 1, independent count 1, funding count 0.

## Reproduce, offline

Run the three phases from the repository root. The walkthrough creates a fresh
database and writes the inputs' fingerprint, decisions and final state into local
JSON files. The last phase reads back the saved decisions so you can check that
the run counts stay the same. [Offline demo](OVERVIEW.md#run-the-offline-demo) ·
[Input fixture](../examples/workload-contract.json) · [Replay code](../src/spe_runtime/workload_replay.py)

## Exact remaining release limitations

- The chief agent has not yet independently accepted this slice. No merge/push/release.
- No authenticated Chief signer, trusted role routing or production adapter;
  caller-provided synthetic identities are explicitly unsuitable for live use.
- One active gap per candidate, one local resume per gap. Multiple missing
  dependencies fail closed; orchestrating their follow-up joins, due-trigger
  reopening and later invalidation of already evaluated candidates is not built.
  The persisted trigger does not create a scheduler or contact a desk.
- Only the answered edition is rebound in this slice. Registry/mandate/outcomes
  are immutable from initial binding; expired context rejects resume. A reviewed
  registry replacement needs an explicit future context-rebinding contract.
- Desk routing is one deterministic logical desk; parallel research, independent
  scouts, multi-reviewer opportunity joins, timeouts and model reasoning remain
  proposed. The toy output rule is not a measured decision-quality improvement.
- Funding verification structure is not a proof of spendable funds. No spend,
  outreach, publication or program commitment is authorized by this output.
- Production schema migration, source access, budget/timeouts, retention, live
  identity and release/host qualification remain separate decisions. Baseline
  schedules and their existing expiry/operating holds are preserved.

The smaller alternative is the existing draft handoff plus manual gap tracking.
This additive boundary supplies durable binding and replay protection without
adopting extra agent calls. It does not justify deploying the wider team design.

## Chief checklist coverage (not an acceptance claim)

The Chief acceptance contract `livepeer-two-workloads/acceptance-v1` was read on
card discovery. Its eight checks map as follows: four-input binding,
Knowledge-only route, correction, partial/unknown, independent progress and
local recovery are exercised. Incentives/authority is partial: unknown amounts
are null, stale registry fails, named operator/tool/application rules are bound,
and no effect is authorized; a reasoned comparison of incentive alternatives
is not implemented. Fork/join/quiet-day team execution is **not implemented**.
The proposed desk sets, timeout joins, correlated-source support weighting and
quiet-day routing therefore have no pass evidence in this slice. Raw origins
and disputes are preserved, but preservation alone is not that capability.

The record layout is intentionally narrower than the full future acceptance
record: no complete scout/challenge payloads, authenticated coverage receipts,
mandate revocation feed or production identity registry. These remain explicit
release/next-slice limitations for the chief agent; this boundary proof is not a claim that
all eight wider checks pass. Existing combined_review's authenticated local
approval gate remains unchanged as well as public_host's draft intake.
