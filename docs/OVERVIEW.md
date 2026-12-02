# How the SPE runtime works

Suppose two customers come back to a Livepeer app. Would they have come back if they had to pay? The answer matters to anyone deciding whether to build the next feature or offer an incentive. The Growth SPE runtime keeps the evidence for questions like this and turns a supported idea into a plan the owner can review.

## The fact book

The **fact book**, also called the **world model**, is the runtime's dated record of what it knows. It covers three subjects. The wider world includes technology and markets. Livepeer includes network capabilities and demand. The SPE itself includes its tools, budget, goals and limits.

Each entry answers a named question and records a value, date and status. A fact from a source points back to the exact input. A fact supplied by an operator points to their signed statement. A derived fact names the facts it used. A missing balance stays unknown. A correction names the fact it replaces and keeps the old entry marked as retracted.

An **edition** is one version of the book. Each new edition records its parent, which facts changed and why. Only a signed human approval makes a draft eligible to serve as the next round's starting point. [Fact and statement fields](../src/spe_runtime/v2/operator_intake.py) · [Edition and change records](../src/spe_runtime/v2/knowledge_edition.py)

## One edition

Temporal remembers where an edition stopped and which human decision it needs. You can start a private cycle manually. The optional guest scheduler checks at 17:00 UTC each day. Starting on its configured first edition date, every third day is an edition day. A new schedule starts paused. The edition runs Knowledge, then Opportunity and Plan as the signed choices permit. [Edition clock](../src/spe_runtime/v2/edition_clock.py) · [Schedule registration](../src/spe_runtime/v2/guest_cadence.py) · [Native worker guide](TEMPORAL-NEXT.md)

```mermaid
---
config:
  themeVariables:
    edgeLabelBackground: "#e5e9ef"
---
flowchart TD
    Sources["Dated source records"] --> K["Knowledge"]
    Inbox["Signed operator statements"] --> K
    K --> E["Draft fact book"]
    E --> H["Human reviews this edition"]
    H -->|Approved| B["Reviewed fact book"]
    B -->|Approved facts and research leads| O["Opportunity checks candidate ideas"]
    O -.->|Missing fact| K
    O -->|Selected opportunities| P["Plan drafts a proposal"]
    P -->|Signed selection| Q["Private plan for the owner"]
    classDef knowledgeStage fill:#d6e9fa,stroke:#447ba3,color:#123650
    classDef opportunityStage fill:#e9ddfb,stroke:#8660ad,color:#3c2357
    classDef planStage fill:#ffe6ad,stroke:#a37121,color:#4c3210
    classDef owner fill:#ceecd8,stroke:#478660,color:#153d28,stroke-width:2px
    classDef record fill:#e5e9ef,stroke:#64748b,color:#253347
    class K knowledgeStage
    class O opportunityStage
    class P planStage
    class H owner
    class Sources,Inbox,E,B,Q record
    linkStyle default color:#253347
```

1. **Start with a known edition.** The operator supplies the last approved edition, permitted source records and a snapshot of the operator inbox. For example, a release note can support a fact about a new feature. A signed inbox statement can supply a fact, correct a previous statement or set a goal. The worker checks the signer and the statement before accepting it. It uses digital fingerprints to identify the exact inputs.
2. **Work out what changed.** On a reporting day, four desks cover Livepeer, technology, markets and the SPE. Knowledge brings their findings together, records missing evidence and prepares a draft edition. A quiet day can end without a new edition. Partial coverage stays visible.
3. **Review the evidence.** An automated reviewer flags issues. A human can approve the exact draft, reject it or request a change. For example, if a chain balance conflicts with an operator's statement, the book can mark the balance as disputed and ask for an explanation.
4. **Test the case for an idea.** Opportunity uses a reviewed edition, the owner’s selected research leads, growth goals, dated incentive rules and earlier outcomes. Three scouts examine buyer need, available capabilities and approaches that worked elsewhere. Opportunity compares ways to help operators, tools or applications, including the option of no incentive. A missing fact can produce a question for Knowledge. Other ideas can still be assessed.
5. **Read the proposed action.** For a reviewed opportunity with enough support, Plan can propose an owner, cost, action, measure, due date and stop rule. The owner can select individual recommendations and research tests and sign the resulting Plan. The operator can use the same cycle ID across stages to collect their results in one report.

## What a reader can see

In a private run, open `report.html` or `report.md` in the report directory printed by `spe-temporal start` when a cycle ID is supplied. Start with **What changed**. Look for the previous and new values and follow the dated source link when one is available. **Open gaps** lists unresolved questions. **Owner’s decision** shows whether a stage is waiting for a signed answer. [Report implementation](../src/spe_runtime/v2/run_report.py)

The Apache 2.0 license covers the runtime source. The repository also includes invented inputs that anyone with a copy can try. Real source exports, inbox statements, run histories and reports stay private. The runtime treats source access and publication as separate permissions. A public edition needs a separate editorial decision and publication step. [License](../LICENSE) · [Source handling](ADAPTERS.md)

## Run the offline demo

This example follows one question from Knowledge into an Opportunity decision. It uses invented data and a simulated reviewer. You only need Python 3.12 or 3.13 and a shell. From the repository root, run the block below. Use `python3.13` in place of `python3.12` if needed. Each run creates a fresh local directory.

```sh
(
  set -e
  mkdir -p .runtime
  demo_dir=$(mktemp -d .runtime/captions.XXXXXX)
  for phase in prepare resolve repeat; do
    PYTHONPATH=src python3.12 -m spe_runtime.workload_replay \
      --db "$demo_dir/demo.db" --fixture examples/workload-contract.json \
      --phase "$phase" --output "$demo_dir/$phase.json"
  done
  echo "$demo_dir"
)
```

Open `resolve.json` in the printed directory. Under `result.captions.result`, the corrected ledger says both repeat captioning jobs used credits. The decision is `park_expansion`. The `revisit_trigger` tells you what would change it. Under `result.funding.result`, the decision is `park_unknown` because nobody supplied a verified balance. In `repeat.json`, both results have `executed: false`. Replaying the same review returned the saved decisions. [Sample input](../examples/workload-contract.json) · [How the replay works](WORKLOAD-CONTRACT.md)

### Run the Temporal demo locally

For a synthetic report you can open in a browser, the Temporal demo runs reporting, opportunities and incentives with simulated approvals. It requires Python 3.12 or 3.13, `uv` and the Temporal CLI. The release CI uses CLI 1.10.1. Install the locked Python dependencies once with `uv sync --locked`. [Demo source](../src/spe_runtime/demo.py)

In one terminal, start your own local development server.

```sh
temporal server start-dev --ip 127.0.0.1 --port 7233
```

In another terminal, run the demo from the repository root.

```sh
SPE_TEMPORAL_ADDRESS=127.0.0.1:7233 uv run --offline --frozen python -m spe_runtime.demo --output .runtime/demo
```

Open `.runtime/demo/reporting-private-draft.html`. The three stage outputs and `acceptance.json` sit beside it. The acceptance file labels the simulated review and records the number of publications, financial actions and model tokens. Stop your development server with Ctrl-C in its terminal.
