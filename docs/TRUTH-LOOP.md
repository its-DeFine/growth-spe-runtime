# Give the next run a fact

You can tell SPE something you know, such as “The owner can review the pilot on Friday.” Choose World, Livepeer or SPE. The next Knowledge run reads your signed words as a fact. Its report shows who said it, when, and when it expires. Each saved version of the fact book is called an edition.

An agent can suggest a fact. Its suggestion waits in a queue until you decide. Approving a suggestion signs its exact words and source for the next edition. Rejecting it keeps it out. The whole edition still goes through its usual signed review.

```mermaid
---
config:
  themeVariables:
    edgeLabelBackground: "#e5e9ef"
---
flowchart TD
    A[Agent suggests a fact] --> B{Owner decides}
    B -->|Reject| C[Keep the reason in the queue history]
    B -->|Approve| D[Signed fact]
    E[Owner adds a fact] --> D
    F[Previous run receives an automatic score] --> G[Owner can add a score and note]
    D --> H[Next Knowledge run]
    G --> H
    H --> I[Reviewed edition and private report]
    classDef knowledgeStage fill:#d6e9fa,stroke:#447ba3,color:#123650
    classDef owner fill:#ceecd8,stroke:#478660,color:#153d28,stroke-width:2px
    classDef record fill:#e5e9ef,stroke:#64748b,color:#253347
    class A,H knowledgeStage
    class B,E,G owner
    class C,D,F,I record
    linkStyle default color:#253347
```

## Run the demo

From the source checkout, install the pinned dependencies with `uv sync --frozen`. The demo then runs offline with the [recorded fixture](../examples/truth-loop.fixture.json). Run it with the local Temporal development server listening on port 7233.

```sh
scripts/demo_truth_loop.sh
```

If you need to start your own local server, run `temporal server start-dev --ip 127.0.0.1 --port 7233 --ui-port 8233` in a separate terminal. Leave it running while you view the two histories.

1. Cycle 1 reads a recorded batch. The Livepeer desk suggests a fact. The script lists the pending suggestion and approves it.
2. The script adds the Friday fact with a seven-day expiry. It gives cycle 1 a human score of 75 and the note “Give the date beside each source.”
3. Cycle 2 starts from cycle 1’s approved edition. All four desks and the reviewer receive both facts and the rating. The script checks their inputs and prints the exact report lines.
4. Open the printed cycle 2 report. **Current truths** shows both facts. **Feedback applied** shows which run you rated, the score and your note. The matching HTML file is beside the Markdown file. Open either printed Temporal history link to see the workflow and its activities. [Local Temporal UI](http://localhost:8233)

Each invocation uses a new private folder under `.runtime/` and a separate queue. Both cycles use a saved fixture and a disposable demo signer. The script removes that signer when it exits. The reports and the server’s workflow histories stay available for the presentation.

## Use your own fact book

Use the existing qualified runtime configuration. Add a `truth` section that identifies the same inbox and operator as the fact-entry form. The signer command reads the receipt from standard input and returns its raw Ed25519 signature. Use your existing signer. [Fact-entry form and signer setup](FACTBOOK-INTAKE.md)

```json
{
  "truth": {
    "inbox": "operator-inbox",
    "operator": "YOUR_REGISTERED_OPERATOR",
    "key_id": "YOUR_REGISTERED_KEY_ID",
    "sign_with": ["/absolute/path/to/your-signer"]
  }
}
```

Pass `--config` before the subcommand or set `SPE_TRUTH_CONFIG` to your configuration file. Otherwise, when `SPE_RUNTIME_CONFIG` is set, the command uses its sibling `active.json` if present, then falls back to the named runtime file. With neither variable set it uses `runtime.json` in the current directory. If it lists several Knowledge admissions, set `SPE_TRUTH_ADMISSION` to the digest for the one you want. An admission identifies the inputs the worker may use.

```sh
uv run spe-truth add "The owner can review the pilot on Friday." --view spe --source "Meeting note" --expires 7d
uv run spe-truth retract 'FACT_ID'
uv run spe-truth proposals
uv run spe-truth approve PROPOSAL_ID
uv run spe-truth reject PROPOSAL_ID --reason "The sample is too small."
uv run spe-truth eval show TEMPORAL_RUN_ID
uv run spe-truth eval set TEMPORAL_RUN_ID --score 75 --note "Give the date beside each source."
```

Use the ID printed by `add` or `approve` to retract a fact. Source and expiry are optional. A fact with no expiry stays current until withdrawn. In the form, choose **Free-form truth**, enter your words, preview the signed record, then submit it.

Start a fresh Knowledge operation with the last approved edition and cutoffs after your changes. The worker fixes a copy of the inbox and feedback at start. A retry uses that same copy. Retraction and expiry keep the original edition available as history. Opportunity and Plan agents use the current truths in their admitted edition. [Start a qualified run](TEMPORAL-NEXT.md)

These evaluations score the whole stage. For feedback on one role’s work, see [Phoenix grading](PHOENIX-GRADING.md). The automatic score is the percentage of known checks that passed. Open `eval show` to see each check, any unknown results and the trace ID when tracing was enabled. If every check is unknown or there is no artifact, the automatic score is empty. A human score from 0 to 100 takes priority. The next run receives the most recently scored evaluation from each stage in the same task, revision, coordination group and release.
