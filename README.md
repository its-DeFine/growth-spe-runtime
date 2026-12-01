# SPE ecosystem runtime

The Growth SPE uses evidence to decide which ideas for growing Livepeer demand deserve a test. This Python runtime prepares that decision for human review. For example, two repeat captioning jobs might suggest buyer demand. If credits paid for both jobs, the reason to expand changes. You can see that decision change in the [offline demo](docs/OVERVIEW.md#run-the-offline-demo).

## From evidence to a plan

| Stage | What it produces |
| --- | --- |
| Knowledge | A dated edition of the fact book. It shows what changed, where the evidence came from and which questions remain open. |
| Opportunity | A set of ideas checked against the reviewed facts, growth goals, incentive rules and earlier outcomes. An idea that needs more evidence can go back to Knowledge with a specific question. |
| Plan | A private proposal for the owner. It names the next action, who would own it, how to measure it and when to stop. |

Temporal records each stage's progress so the worker can pause for a signed human decision and resume. An operator starts each stage with a fixed set of inputs. Stages that share a cycle ID can appear in one private HTML or Markdown report. Publication and spending require separate decisions outside the runtime.

## Start here

- [Developer overview and offline demo](docs/OVERVIEW.md) — follow one cycle and try the captioning example using only Python and the included sample data.
- [Native worker guide](docs/TEMPORAL-NEXT.md) — install the locked dependencies, prepare private inputs, submit a signed review and recover a run. The command is `spe-temporal`.
- [Live run guide](docs/LIVE-RUN.md), [truth loop](docs/TRUTH-LOOP.md) and [item review and memory](docs/REVIEW-AND-MEMORY.md) — run a real cycle, tell the runtime what is true, and review items one by one.
- [Demo script](DEMO.md) — a ten-minute walkthrough of a live cycle.
- [Offline wheel builder](scripts/build_offline_wheel.py) — package a committed revision with its Git ID. With the build backend cached, run `python3 scripts/build_offline_wheel.py HEAD --out-dir dist`.

## License

The runtime source is available under [Apache License 2.0](LICENSE). Keep the [upstream attribution](NOTICE) with redistributed copies. Private source records, signed statements and reports stay with the operator.
