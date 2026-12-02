# Walk through a live SPE cycle

Follow one edition from source collection to the owner's decisions in Knowledge, Opportunity and Plan. This walkthrough uses the shipped local configuration, live public sources, an authorized Codex subscription and browser confirmation on macOS. For a first look with no model calls or signing setup, use the [offline captioning demo](docs/OVERVIEW.md#run-the-offline-demo).

## Prepare a local checkout

Use a fresh checkout, Python 3.12 or 3.13, uv, the Temporal CLI and a signed-in Codex CLI with access to the configured model. Run the commands from the repository root. Check the model and token limits in the [local configuration](deploy/local-live/runtime.json) before making live calls.

In one terminal, install the locked dependencies and start Temporal. Keep it running during the demo.

```sh
uv sync --locked
mkdir -p -m 700 .runtime
temporal server start-dev --ip 127.0.0.1 --port 7233 --ui-port 8233 --db-filename .runtime/temporal.db
```

In a second terminal, collect the public sources. This step prints what the feeds returned and saves the intake locally. It uses no model calls.

```sh
scripts/run_live_cycle.sh --collect-only
```

## Follow the agents and review their work

For the local browser walkthrough, initialize the software signer and start the review runner. It uses the intake you just collected. The model work begins here. Keep this terminal open. The signer runs under your local account, so use this mode on a machine you trust. For an owner-controlled external signer, follow the [external signing guide](docs/LIVE-RUN.md#current-private-cycle-with-an-external-signer).

```sh
uv run --frozen python scripts/setup_local_trust.py --artifact-click
scripts/review.sh artifact
```

Open [Temporal Web](http://localhost:8233) and choose **Workflows** in the default namespace. The runner prints a direct history link and report path as each stage starts. Source selection and discovery come before the Knowledge desks appear there. On macOS the runner opens each available stage review in your browser.

| Stage | What to look for | Your decision |
| --- | --- | --- |
| Knowledge | Four desks review Livepeer, technology, markets and SPE resources. Open a source and compare it with the claim. | Select the facts and research leads to carry forward. Add feedback where useful and choose **Go to the next stage**. |
| Opportunity | Three scouts examine buyer demand, available capabilities and ideas from other markets. Inspect the shortlist and its evidence gaps. | Select the ideas to develop and choose **Go to the next stage**. An empty shortlist can end the cycle here. |
| Plan | Read the proposed actions or research tests, the checkpoint and the reasons to stop. | Select the items to keep and choose **Finish review**. The result is a private plan. Spending and outreach need separate decisions. |

If you close an unfinished browser review, reopen its link from the running terminal. If you stopped the runner, use `scripts/review.sh artifact` again to resume the same open edition. The private report records completed decisions. A missing usage receipt can block further model calls. Read the reported reason before starting another edition. [Live run and recovery guide](docs/LIVE-RUN.md)

## See how feedback carries forward

The review forms accept item-level feedback. The runtime also supports signed owner statements, run-level scores and optional human or agent grading in Phoenix. The [truth and feedback guide](docs/TRUTH-LOOP.md) includes a local two-cycle demonstration with recorded model replies. For grading individual agent outputs and passing selected feedback to the next run, see [Phoenix grading](docs/PHOENIX-GRADING.md).
