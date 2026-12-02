# Offline Knowledge → Opportunity replay

The captioning demo uses a SQLite database to record an evidence gap, a
correction and the decision to revisit an idea. Knowledge (W1) supplies
evidence. Opportunity (W2) evaluates the candidate. The fixture's
`synthetic:chief` marks the review of a specific edition. The native worker
uses externally signed human decisions. [Native worker guide](TEMPORAL-NEXT.md)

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

## What the fixture covers

This replay handles one active gap per candidate. A second unresolved
dependency keeps the candidate paused. Returning the same reviewed answer
reuses the saved decision. A revisit trigger records what would justify a
later review. The demo uses fixed inputs and a simulated reviewer.
For the parallel desks, scouts and owner review in an edition, see the
[runtime overview](OVERVIEW.md#one-edition).
