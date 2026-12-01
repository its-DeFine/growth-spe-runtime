# Run one local SPE cycle

**A live local cycle ran on 1 December 2026.** It fetched the seven public feeds, ran the Knowledge and Opportunity stages on a local Temporal development server with live subscription model calls, and stopped for a signed review. No plan was produced.

## What actually ran

The collector saved cycle `live-20261201T155616Z` between 17:56:16 and 17:56:23 Athens time. Each row below identifies one HTTP response by the first 12 characters of its SHA-256 hash. The full hashes, source URLs, retrieval times and parsed records are in `deploy/local-live/state/public-sources.db`.

| Source | Records | Response bytes | SHA-256 prefix |
| --- | ---: | ---: | --- |
| Latest forum topics | 30 | 40,795 | `2bc2d0e0f5c1` |
| Documentation index | 1 | 68,356 | `fc423ce0a1ea` |
| Go Livepeer releases | 3 | 89,772 | `b5d301fa43b0` |
| Arbitrum finalized block | 1 | 1,964 | `2b2f1d6b4b36` |
| Forum demand discussion | 13 | 91,152 | `0e5a178a263d` |
| Forum yield discussion | 2 | 23,609 | `6712488a7380` |
| Forum survey discussion | 1 | 29,415 | `27c5a0c170a9` |

The runner admits the first record from each feed and labels this coverage partial. The Knowledge desks can read short excerpts. The fact book can cite the demand post, documentation index and release directly. A forum post establishes what someone reported. A finalized block establishes chain context.

Temporal was listening on ports 7233 and 8233. The intake snapshot above started no workflows and used no model tokens. A later cycle the same day used a local signing key (`scripts/setup_local_trust.py`): Knowledge made 5 measured model calls (159,145 input and 1,416 output tokens) and its edition received a signed approval; Opportunity then made 4 measured calls (118,286 input tokens) and proposed no ideas. A live run needs the owner’s public review registry and current revocation file. A separate test exercised all three workflows on a disposable Temporal server with recorded model behaviour and a test signer. That test produced a three-stage HTML report.

## Start the run

1. Resolve live-call permission first. The intended route is the signed-in local `codex` command on the owner’s subscription. Keep API keys out of the configuration.
2. Put the trusted public issuer registry in `deploy/local-live/trust/issuers.json` and its current revocation snapshot in `deploy/local-live/trust/revocations.json`. The default audience is `spe-local-live`. It needs an authorized `operator` and `final-reviewer`. The same person can hold both roles. Keep the signing key with the signer.
3. Put any already signed operator statements in `deploy/local-live/state/inbox/` before starting. A plan needs a signed goal, an approved budget fact and a feasible proposal. The public feeds cannot establish the owner’s goal or budget. A later cycle uses the last signed edition as its parent.
4. From the repository root, run the following command and keep the terminal open.

```sh
scripts/run_live_cycle.sh
```

For public intake alone, run `scripts/run_live_cycle.sh --collect-only`. This command can resume a partial fetch without contacting Temporal or Codex.

The full command checks the Temporal namespace. It runs the qualified worker for Knowledge, Opportunity and Plan in turn. It prints each workflow and run ID, a direct link to its history, measured token counts and the absolute HTML path. The local dashboard is [Temporal Web](http://localhost:8233). The three histories have the type `spe.workload`.

## Review each stage

Open the printed `report.html`. Knowledge shows the fact book. Opportunity shows ideas and evidence gaps. Plan shows the proposed action, owner and stop rule. Each stage that produces a reviewable draft waits for its own signed decision.

While reviewing Knowledge, you can place vetted proposal terms in `deploy/local-live/state/planning.json`. Opportunity reads them after the edition is approved. The file names an approved `budget_fact_id` and its `budget_currency`. Its `ideas` object maps proposal IDs to the existing `IdeaInputs` type. Its `actions` object maps those IDs to lists of `PlanAction` records. Evidence references must match fact IDs and hashes in the approved edition. The runner freezes these terms for Plan. Missing funding or an unverified proposal can leave research questions and no plan. The [runner test](../tests_temporal/test_live_cycle.py) contains a complete example with synthetic inputs.

Use a second terminal to sign. Set `PENDING` to the printed review-binding file. Set `ISSUER` and `KEY_ID` to the values in your public registry. Set `OPERATOR_KEY_REF` locally to your own signing-key reference. Choose a new `SIGNED` filename under the private state directory for each decision.

```sh
uv run --frozen python -m spe_runtime.v2.live_review \
  --config deploy/local-live/active.json --pending "$PENDING" \
  --issuer "$ISSUER" --key-id "$KEY_ID" --decision approve --out "$SIGNED" \
  --sign-with openssl pkeyutl -sign -rawin -inkey "$OPERATOR_KEY_REF" -in /dev/stdin
```

The helper shows the workflow, run and artifact hash. Type `approve` only after reading that draft. It verifies the signature against the public registry. For a rejection, use `--decision reject` and type `reject`. An existing external signer can also produce the native envelope. The format is [documented here](TEMPORAL-NEXT.md#bind-a-private-run).

Submit the signed file with the admission and run ID printed by the waiting runner.

```sh
uv run --frozen spe-temporal --config deploy/local-live/active.json \
  review "$ADMISSION" "$RUN_ID" approve "$SIGNED"
```

Use the same decision in both commands. The worker verifies and records it before the next stage can start. The final success message requires three completed report sections, three approvals and at least one plan item.

## Find the report or resume

- The report stays at `deploy/local-live/state/reports/<cycle-hash>/report.html`. Beside it, `stages.json` holds the stage decisions. All three stages update the same report.
- To interrupt, press Ctrl-C. The local worker exits. Run the same command to resume a pending cycle. The existing Temporal run, inputs and usage ledger stay in place. After inspecting a closed unsuccessful cycle, use `--new` to request a fresh one. An unresolved provider reservation still blocks calls.
- The model is `gpt-6.2-sol`. The admission limits in `deploy/local-live/runtime.json` are 600,000 tokens per stage and 6,000,000 per UTC month for this state directory. Codex reports actual usage after each call. It can exceed a single-call allowance. The ledger retains such a reply and stops further calls. Subscription billing was not measured.
- Trace export turns on only if the local HTTP trace receiver accepts an empty OTLP message at `127.0.0.1:4318/v1/traces`. The report and workflow history work with tracing off. Keep the dev server, state, inbox and reports local. The plan’s outgoing delivery is disabled.

## Use the truth commands

The runner writes a normal qualified configuration at `deploy/local-live/active.json`. It keeps one Knowledge admission, one state directory and the same task, revision, coordination and release across cycles. Point the `spe-truth` commands at that file. The `truth` section in the base config names your operator, key ID, inbox and signer. The runner preserves that section.

```sh
export SPE_TRUTH_CONFIG="$PWD/deploy/local-live/active.json"
uv run --frozen spe-truth proposals
uv run --frozen spe-truth eval show "$RUN_ID"
```

The evaluation command uses the Temporal **run ID**. A later cycle consumes facts and feedback through the qualified worker.
