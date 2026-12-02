# SPE runtime v0.5.0: live demo script

This is a real run with live Livepeer sources, live model calls and real Temporal workflows. Nothing here is a mock-up.

## Before you start (5 minutes before)

1. Terminal 1: `temporal server start-dev --ip 127.0.0.1 --ui-port 8233 --db-filename ~/.spe-local/temporal.db`
2. Open the dashboard: http://localhost:8233
3. Terminal 2, from the repo root: `uv sync --frozen`
4. First time only: `uv run --frozen python scripts/setup_local_trust.py`. This creates your local signing key in `~/.spe-local/`, which never leaves the Mac.

## The demo (about 10 minutes)

| Step | What you do | What you say |
|---|---|---|
| 1 | Show the dashboard | "Every cycle is a durable Temporal workflow. If a worker crashes, it resumes where it left off and nothing is sent twice." |
| 2 | `scripts/run_live_cycle.sh` | "It fetches 7 public Livepeer sources right now: forum, docs, go-livepeer releases, the Arbitrum chain." Point at the record counts as they print. |
| 3 | Click the printed workflow link | "This is the run, live. Each desk is a step: Livepeer, world and technology, market, SPE, then a reviewer." |
| 4 | Open the printed `report.html` | "This is the fact book: dated, sourced facts in three views. Every fact links to its source." |
| 5 | Approve the edition (commands below) | "Nothing enters the fact book without a signed human decision." |
| 6 | Add a truth: `uv run --frozen spe-truth add "<your statement>" --view livepeer --expires 7d` | "We tell it what is true in plain words. It treats this as true from the next run." |
| 7 | `uv run --frozen spe-truth proposals`, then `spe-truth approve <id>` | "The agents propose facts. Only the ones we approve get in." |
| 8 | `uv run --frozen spe-truth eval set <run-id> --score 70 --note "..."` | "Every run is scored. We can revise the score, and our feedback goes into the next run." |
| 9 | `scripts/run_live_cycle.sh --new` and open the new report | "The next run shows our truth under **Current truths** and our note under **Feedback applied**." |

Reviewing (step 5) happens in a second terminal tab, in two steps:

```sh
scripts/review.sh          # opens the report and prints the summary; signs nothing
scripts/review.sh items    # opens a local page: tick the items to keep, comment on the rest, sign once
```

`scripts/review.sh approve` or `scripts/review.sh reject` decides the whole draft in one go. Comments and left-out items come back in the next report under **Your earlier comments**, and an unchanged fact is not reported as new again.

Point `spe-truth` at the live config first: `export SPE_TRUTH_CONFIG="$PWD/deploy/local-live/active.json"`.

## If something goes wrong on stage

- Each live cycle takes a few minutes, because every desk makes a real model call. Start one before you talk, and show the finished one from earlier in the dashboard.
- If a model call fails, the cost gate stops further calls and the report says so. That is the safety design working. Show the report and say so.

## What is next (say it honestly)

- Phoenix evaluation and tracing on every run. The scores exist today; the Phoenix view comes next.
- An always-on deployment with a public dashboard link.
- One public report every 3 days, posted on the site.
- An open-source release with a forum thread for feedback.
