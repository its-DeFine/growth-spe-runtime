# Run one local SPE cycle

Choose where the worker runs and where you will sign each stage decision.

| Run path | Start here |
| --- | --- |
| Local browser review | From the checkout root, run `scripts/run_live_cycle.sh --collect-only` to save public intake. Then [set up the local signer and open the artifact](#confirm-research-stages-from-the-artifact). |
| Local worker with an external signer | [Prepare the private runtime and signer executables](#current-private-cycle-with-an-external-signer), then run `scripts/run_live_cycle.sh` with that runtime configuration. |
| Unattended Linux guest | [Install the guest services](../deploy/pc2/containers/README.md). The guest runs the worker and Temporal. You review and sign from your enrolled device. |

For an existing cycle, [find its report or resume it](#find-the-report-or-resume). The [1 December 2026 run record](#what-actually-ran) is at the end.

## Choose the public sources for a new cycle

Set the top-level `source_catalog` field in the runtime configuration before the cycle starts.

| Value | Sources the collector requests |
| --- | --- |
| `"livepeer-7"` (legacy and omitted setting) | Livepeer's forum index, three forum threads, docs index, legacy node releases and a finalized Arbitrum block. |
| `"ecosystem-25"` | The same seven, plus releases for the new Livepeer node, the official blog, 13 competitor feeds and three world technology feeds. |
| `"gpu-market-v1"` (shipped configuration) | 31 feeds covering Livepeer, targeted arXiv research, GPU suppliers, company news, independent reporting and GPU market data. |

New Knowledge reviews show dated research papers, competitor news and GPU market findings above the other proposals. Open the article, review what it supports, and choose which findings to send to Opportunity. If a category has no new supported result, the review shows the gap.

The shipped profile uses the wider intake for new cycles. To collect only the seven Livepeer sources, set `"source_catalog": "livepeer-7"`. Existing cycles keep their saved source list. The feed lists include each source's address and item limit. See the [Livepeer feeds](../src/spe_runtime/source_lists/livepeer.json), [competitor feeds](../src/spe_runtime/source_lists/competitors.json) and [world technology feeds](../src/spe_runtime/source_lists/world_technology.json).

A catalog lists available feeds. A completed collection records what each feed actually returned. A cycle keeps its catalog when resumed. Checkpoints created before this setting use the original seven. If collection reports incomplete intake, resume the same cycle to reuse successful snapshots and retry missing sources. For the five optional editorial feeds in `gpu-market-v1`, an HTTP 403 is saved as unavailable coverage with no records. The cycle can continue with that gap.

## Review source choices and give the next run guidance

1. The collector saves the records returned by the cycle’s feeds. The research agent reads a preview of every saved record and gives a reason for each choice. A **Use** record can support a proposed claim. A **Background** record can explain the setting. A **Skip** record stays out of claim extraction. For example, a node release can establish a software change. A claim about buyer demand needs evidence about buyers.
2. Open the private review with `scripts/review.sh items`. Under **Source decisions**, rate an individual choice. Under a claim, **Keep in this draft?** records your evidence decision. **Rate claim relevance** tells the researchers whether it was worth showing. You can keep a well-documented bad idea and rate it low for future research.
3. Choose **Share rating for future research** to let future runs use that example and your reason. You can also save a rating privately. To use a saved claim comment as coaching for future runs, load it into a rating and share it. Each run freezes its guidance before making its first selection.
4. Open **World notebook**. SPE, Livepeer and Market each have a separate writing space. **Save privately** keeps the note on this machine. **Share with SPE as context** lets the configured research agents use it when forming suggestions. Share it before Knowledge starts to include it in that cycle and its later stages. **Share for source checks** asks the next run to check it against saved public evidence. Read its verdict and any quoted sources here. **Save for my signature** prepares a premise. Open that note’s terminal command to review and sign its exact text. Agents can then use it as an owner premise in the relevant Knowledge run.
5. Use **Source updates** for a new link, a place to look, or advice about what to favor or skip. You can write here before the first search. Saving privately keeps the update local. Sharing lets the private researchers use it in future source and link choices. Only queries prepared from public inputs go to search services.
6. Open **Next step**. **Save privately** keeps a notebook entry on your computer. The agents receive only the entries you explicitly share or sign. If this cycle has already selected its sources, newly shared questions wait for the next source selection. To use a note as owner input in the current, unstarted Knowledge stage, mark it as a premise before continuing.
7. In browser confirmation mode, open **Open current stage review**. Your saved choices appear on the Knowledge artifact. Review the items and feedback, then choose **Go to the next stage**. Each review links to its workflow history in Temporal. The next artifact opens when ready. **Finish review** signs the Plan item choices. Only **Yes** items enter the final private Plan. If none are selected, the cycle closes without an approved Plan. A rejected stage ends the cycle. With an external signer, use the terminal command shown under **Next step**. On macOS with a registered local launcher, **Set up YubiKey and continue** or **Continue to signed Knowledge review** opens a new Ghostty window. Complete any required enrollment there, then review the marked premises and the stage decision. Review the proposed claims and sign your choices there. Closing the preview simply ends the local editor.

To run source selection on an existing, complete intake before hardware enrollment, use `scripts/run_live_cycle.sh --select-sources`. It reads the saved records and reuses the same selection when resumed. Older claim drafts retain their original decisions alongside the new source review.

## Confirm research stages from the artifact

For a saved local intake, initialize the software signer once and start the browser review from the checkout.

```sh
uv run --frozen python scripts/setup_local_trust.py --artifact-click
scripts/review.sh artifact
```

The Knowledge form shows each source claim and each agent proposal, including its source, any recorded source checks and your saved feedback. You can edit each choice before continuing. The runtime records your choices in a private receipt for that exact draft. Opportunity receives research proposals marked **Yes**, along with their sources, checks and comments. Declined and pending proposals stay in your private review history. Shared notebook entries already travel as background. They need no additional click here. Local processes running under your Mac account can also use this signer. Approval of a Plan records research decisions. Spending, publishing and executing the Plan require separate authority. To resume the same intake, run `scripts/review.sh artifact` again. The local browser-mode model settings are in `deploy/local-live/artifact-click.json`.

## Choose the model

In [the runtime configuration](../deploy/local-live/runtime.json), `models.shared_provider` selects how models are assigned. If you set `SPE_RUNTIME_CONFIG`, edit that file instead.

| What you want | Set `models.shared_provider` to | Where to choose the model |
| --- | --- | --- |
| One model for all eight roles | `"subscription"` | Edit `models.providers.subscription`. Every configured role uses this profile. |
| A model for each role | `null` | Set each entry in `models.roles` to the provider profile you want for that role. |

For example, the buyer scout can use Sol while the other seven roles use Astra.

1. Under `models.providers`, copy the `subscription` entry to a new entry named `sol`. In that copy, set `model` to `"gpt-6.2-sol"`. You can also change its effort and speed.
2. Set `models.roles.buyer_scout.primary` to `"sol"`. Leave the other seven roles pointing to `"subscription"`.
3. Set `models.shared_provider` to `null`. To switch all eight back to Astra, set it to `"subscription"` again. Your per-role choices stay saved. Per-role fallbacks apply only in per-role mode.

The default shared profile has these settings.

| Setting | Default | What it selects |
| --- | --- | --- |
| `model` | `gpt-6.2-astra` | The Codex model used by the analysts, scouts, editor, challenger, reviewer and plan writer |
| `reasoning_effort` | `xhigh` | Reasoning effort for each call |
| `service_tier` | `priority` | Fast mode for this model |

Use `codex debug models --bundled` to see which efforts and tiers your installed CLI lists for each model. Remove `service_tier` to use the normal service default. The runner passes these settings directly to Codex. Change them before starting a new run. Resume an existing workflow with the settings it started with.

## Check for duplicates

Knowledge checks the saved source records as it prepares the run. Its report counts exact repeats, revisions and related forum threads separately. A topic title can point to a discussion whose individual replies supply new evidence. Each reply keeps its own citation.

To inspect the current cycle’s duplicate report directly, run this command from the runtime checkout. It reads the saved intake without fetching sources or starting a model.

```sh
uv run --frozen python -m spe_runtime.v2.source_duplicates --config "${SPE_RUNTIME_CONFIG:-deploy/local-live/runtime.json}"
```

The private claim review also flags repeated agent suggestions with matching wording and attribution. Your individual choices and comments stay attached to their original items.

## Current private cycle with an external signer

Start with an owner-controlled runtime and review terminal. Install the locked dependencies with
`uv sync --frozen`. For a fresh runtime, provide an Ed25519 public PEM and two domain-specific
external signer executables. Each reads the canonical request from stdin and returns 64 raw
signature bytes. The owner controls the private key and confirms each request.

```sh
uv run --frozen python scripts/setup_external_trust.py --runtime-dir "$NEW_RUNTIME_DIR" \
  --public-key "$PUBLIC_PEM" --sign-operator "$OPERATOR_SIGNER" --sign-review "$REVIEW_SIGNER"
export SPE_RUNTIME_CONFIG="$NEW_RUNTIME_DIR/runtime.json"
```

Use the same absolute `SPE_RUNTIME_CONFIG` in each terminal. Start Temporal on the configured
loopback address. Enter the real goal, budget and established facts before starting the cycle.
The optional offer fields record who is available, the quoted total for the described work
and its expiry. A quote is separate from the budget ceiling.

```sh
uv run --frozen spe-truth goal add "$GOAL" --id "$GOAL_ID" --measure "$MEASURE"
uv run --frozen spe-truth budget set "$USD_LIMIT" --until "$UTC_EXPIRY"
uv run --frozen spe-truth add "$OFFER_SCOPE" --view spe --source "$SOURCE" \
  --available-owner "$AVAILABLE_OWNER" --total-usd "$QUOTED_TOTAL_USD" --expires "$VALID_DAYS"
scripts/run_live_cycle.sh
```

Use a duration such as `7d` for `VALID_DAYS`. For a general fact, omit the offer fields.
When there are no supplied proposal terms, the synthesis editor drafts actions against the
signed Knowledge edition. The owner checks the offer's scope, cost, goal, evidence and
actions in Opportunity. Missing evidence leaves research questions. A free-text red line
needs an independent action check. Previously supplied `planning.json` terms remain supported.

After collection, run `scripts/review.sh items` to inspect the proposed claims alongside their sources and save private feedback before key enrollment. Once a stage is waiting for a signature, run `scripts/review.sh show --cli` to inspect it. Use
`scripts/review.sh items --cli` for Knowledge and Opportunity. Use
`scripts/review.sh approve --cli` or `scripts/review.sh reject --cli` for the entire stage,
including Plan. The reviewer verifies accepted decisions from the workflow result. A real
cycle still needs the authorized subscription, public sources and separate human decisions.

## Start the run

The paths below use the shipped configuration. With a separate runtime, resolve its trust and state paths from the directory containing `SPE_RUNTIME_CONFIG`.

1. Resolve live-call permission first. The intended route is the signed-in local `codex` command on the owner’s subscription. Keep API keys out of the configuration.
2. Put the trusted public issuer registry in `deploy/local-live/trust/issuers.json` and its current revocation snapshot in `deploy/local-live/trust/revocations.json`. The default audience is `spe-local-live`. It needs an authorized `operator` and `final-reviewer`. The same person can hold both roles. Keep the signing key with the signer.
3. Put any already signed operator statements in `deploy/local-live/state/inbox/` before starting. An actionable plan needs a signed goal, a supported budget and a feasible proposal. Reviewed research questions with a private test can produce a research-only Plan. The public feeds cannot establish the owner’s goal or budget. A later cycle uses the last signed edition as its parent.
4. From the repository root, run the following command and keep the terminal open.

```sh
scripts/run_live_cycle.sh
```

For public intake alone, run `scripts/run_live_cycle.sh --collect-only`. This command can resume a partial fetch without contacting Temporal or Codex.

The full command checks the Temporal namespace. It runs the qualified worker for Knowledge, Opportunity and Plan in turn. It prints each workflow and run ID, a direct link to its history, measured token counts and the absolute HTML path. The local dashboard is [Temporal Web](http://localhost:8233). The three histories have the type `spe.workload`.

## Review each stage

On macOS, the runner opens the private report when a new stage is ready for review. You can also open the printed `report.html`. Knowledge shows the fact book. Opportunity shows ideas and evidence gaps. Plan shows the proposed action, owner and stop rule. Each stage that produces a reviewable draft waits for its own signed decision.

While reviewing Knowledge, you can place vetted proposal terms in `deploy/local-live/state/planning.json`. Opportunity reads them after the edition is approved. The file names an approved `budget_fact_id` and its `budget_currency`. Its `ideas` object maps proposal IDs to the existing `IdeaInputs` type. Its `actions` object maps those IDs to lists of `PlanAction` records. Evidence references must match fact IDs and hashes in the approved edition. The runner freezes these terms for Plan. Missing funding or an unverified proposal can leave research questions and no plan. The [runner test](../tests_temporal/test_live_cycle.py) contains a complete example with synthetic inputs.

Use a second terminal to sign. Set `PENDING` to the printed review-binding file. Set `ISSUER` and `KEY_ID` to the final reviewer in your public registry. Set `REVIEW_SIGNER` to the absolute path of that reviewer’s signing executable. For the local software signer installed above, use `$PWD/scripts/sign_local.sh`. Choose a new `SIGNED` filename under the private state directory for each decision.

```sh
runtime_config=${SPE_RUNTIME_CONFIG:-deploy/local-live/runtime.json}
active_config="$(dirname "$runtime_config")/active.json"
uv run --frozen python -m spe_runtime.v2.live_review \
  --config "$active_config" --pending "$PENDING" \
  --issuer "$ISSUER" --key-id "$KEY_ID" --decision approve --out "$SIGNED" \
  --sign-with "$REVIEW_SIGNER"
```

The helper shows the workflow, run and artifact hash. Type `approve` only after reading that draft. It verifies the signature against the public registry. For a rejection, use `--decision reject` and type `reject`. An existing external signer can also produce the native envelope. The format is [documented here](TEMPORAL-NEXT.md#bind-a-private-run).

Submit the signed file with the admission and run ID printed by the waiting runner.

```sh
uv run --frozen spe-temporal --config "$active_config" \
  review "$ADMISSION" "$RUN_ID" approve "$SIGNED"
```

Use the same decision in both commands. The worker verifies and records it before the next stage can start. The final success message requires all three report sections to record signed approval or accepted changes. The Plan must contain an approved action or research item.

## Find the report or resume

- The report stays at `deploy/local-live/state/reports/<cycle-hash>/report.html`. Beside it, `stages.json` holds the stage decisions. All three stages update the same report.
- To interrupt, press Ctrl-C. The local worker exits. Run the same command to resume a pending cycle. The existing Temporal run, inputs and usage ledger stay in place. After inspecting a closed unsuccessful cycle, use `--new` to request a fresh one. An unquantified provider call blocks new calls. Where an approved reservation covers an uncertain call, its held tokens still count against the applicable budgets.
- The example configuration uses the shared model selected above. The admission limits in `deploy/local-live/runtime.json` are 600,000 tokens per stage and 6,000,000 per UTC month for this state directory. Codex reports actual usage after each call. It can exceed a single-call allowance. The ledger retains such a reply and stops further calls. Subscription billing was not measured.
- To share one token limit across intake, Knowledge, Opportunity and Plan, set `budget.edition_tokens`. Existing stage and UTC-month limits still apply. For example, a fictional edition with a 9,000-token pool and a 20,000-token monthly limit can set both `edition_tokens` and `stage_tokens` to 9000, and `monthly_tokens` to 20000. Only unpriced token routes can make new calls under this policy.

For an already qualified edition, stop its runner and worker using the deployment procedure. Retain the original active configuration and prepare a sibling copy with only the token budgets changed. Use the active configuration that lists every admitted stage. Record the budget decision before installing the new configuration and restarting the same edition.

```sh
uv run --frozen python -m spe_runtime.v2.edition_budget transition --previous-config OLD_ACTIVE --config NEW_ACTIVE --cycle CYCLE
uv run --frozen python -m spe_runtime.v2.edition_budget status --config NEW_ACTIVE --cycle CYCLE
```

The status shows measured tokens, the full bounds held for unresolved calls and the remaining allowance for the edition and month. An unquantified call leaves the applicable remainder unknown. A budget transition preserves original admission pins, call records and retry decisions.

- Trace export turns on only if the local HTTP trace receiver accepts an empty OTLP message at `127.0.0.1:4318/v1/traces`. The report and workflow history work with tracing off. Keep the dev server, state, inbox and reports local. The plan’s outgoing delivery is disabled.

## Use the truth commands

The runner writes a normal qualified configuration at `deploy/local-live/active.json`. It lists the current cycle’s admitted stages, including the Knowledge admission used by the truth commands. The state directory and the task, revision, coordination and release identifiers carry across cycles. Point the `spe-truth` commands at that file. The `truth` section in the base config names your operator, key ID, inbox and signer. The runner preserves that section.

```sh
runtime_config=${SPE_RUNTIME_CONFIG:-deploy/local-live/runtime.json}
export SPE_TRUTH_CONFIG="$(dirname "$runtime_config")/active.json"
uv run --frozen spe-truth proposals
uv run --frozen spe-truth eval show "$RUN_ID"
```

The evaluation command uses the Temporal **run ID**. A later cycle consumes facts and feedback through the qualified worker.

## Discover public leads for the current cycle

After collecting the public inputs, run `scripts/review.sh discover`. This runs discovery, opens its private review on the Mac and keeps the form available until you close it. The normal Knowledge runner also performs discovery before a new admission. For the machine-readable result alone, run `scripts/run_live_cycle.sh --discover-sources`.

The configured research model proposes a menu of up to six public queries and selects up to three to run. New cycles can search Hacker News, GitHub, Crossref and procurement notices on Tenders Electronic Daily. Older discovery checkpoints keep their original three indexes. Read the gap, query and reason beside each search. For example, a repository may show how a developer integrated a video tool. Evidence of paying customers requires a different source.

Rate the search and each link separately. Share a rating to guide future research. The search services receive only public queries. The private results file is `state/source-discovery.json` under the configured runtime directory. Its links are leads for review. Model calls use the existing Knowledge budget. Repeating the command reopens the recorded result.

## What actually ran

**Historical record, 1 December 2026.** A live local cycle ran that day. It fetched the seven public feeds, ran the Knowledge and Opportunity stages on a local Temporal development server with live subscription model calls, and stopped for a signed review. No plan was produced.

The collector saved cycle `live-20261201T155616Z` between 17:56:16 and 17:56:23 Athens time. Each row below identifies one HTTP response by the first 12 characters of its SHA-256 hash. On that installation, the collector stored the full hashes, source URLs, retrieval times and parsed records in `deploy/local-live/state/public-sources.db`.

| Source | Records | Response bytes | SHA-256 prefix |
| --- | ---: | ---: | --- |
| Latest forum topics | 30 | 40,795 | `2bc2d0e0f5c1` |
| Documentation index | 1 | 68,356 | `fc423ce0a1ea` |
| Go Livepeer releases | 3 | 89,772 | `b5d301fa43b0` |
| Arbitrum finalized block | 1 | 1,964 | `2b2f1d6b4b36` |
| Forum demand discussion | 13 | 91,152 | `0e5a178a263d` |
| Forum yield discussion | 2 | 23,609 | `6712488a7380` |
| Forum survey discussion | 1 | 29,415 | `27c5a0c170a9` |

That run admitted the first record from each feed and labeled its coverage partial. The Knowledge desks could read short excerpts. The fact book could cite the demand post, documentation index and release directly. A forum post establishes what someone reported. A finalized block establishes chain context.

Temporal was listening on ports 7233 and 8233. The intake snapshot above started no workflows and used no model tokens. A later cycle the same day used a local signing key (`scripts/setup_local_trust.py`): Knowledge made 5 measured model calls (159,145 input and 1,416 output tokens) and its edition received a signed approval; Opportunity then made 4 measured calls (118,286 input tokens) and proposed no ideas. A live run needs the owner’s public review registry and current revocation file. A separate test exercised all three workflows on a disposable Temporal server with recorded model behaviour and a test signer. That test produced a three-stage HTML report.
