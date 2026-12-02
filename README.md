# SPE ecosystem runtime

The Growth SPE uses evidence to decide which ideas for growing Livepeer demand deserve a test. This Python runtime prepares that decision for human review. For example, two repeat captioning jobs might suggest buyer demand. If credits paid for both jobs, the reason to expand changes. You can see that decision change in the [offline demo](docs/OVERVIEW.md#run-the-offline-demo).

The first completed run proposed tests for [Lao subtitles and microscope focus checks](docs/WORKLOAD-EXAMPLES.md). Each example identifies who might pay, what they would buy and what evidence would justify proceeding.

## From evidence to a plan

One cycle has three human decisions. The owner chooses which claims to accept, which opportunities to pursue, and which plan recommendations and research tests to keep.

1. **Collect the sources.** The collector saves records with their source links and retrieval times. A forum post proposing a pilot documents that someone suggested it. A claim that the pilot ran needs a source showing what happened.

2. **Draft claims (Knowledge).** On a reporting day, four analysts work in parallel.

   - **Livepeer** tracks changes on the network.
   - **Technology** checks relevant tools and software.
   - **Markets** looks for changes in the market and among competitors.
   - **The SPE** checks the project's own goals, resources and limits.

   The runtime brings their findings into one dated draft. A reviewer checks the support for its claims and flags gaps. The owner can see what changed and where the information came from.

3. **Choose which claims count as evidence.** The owner reviews each proposed change and can keep all, some or none. They can add feedback to any claim. The review form asks for a reason for each claim they leave out. One signature records the exact selection. Only accepted changes enter the fact book used in the next stage.

4. **Find and select opportunities.** Three agents examine the approved facts in parallel.

   - The **buyer scout** looks for evidence of an unmet buyer need.
   - The **capability scout** looks for work the ecosystem has the tools or resources to do.
   - The **market scout** looks for an approach that has worked elsewhere and could apply here.

   Scouts can combine multiple reviewed sources into a new idea. The review distinguishes sourced observations from the proposed arrangement and identifies how repeat usage would reach Livepeer. The editor records why each idea was kept, merged, deferred or excluded. The owner selects which ideas go into planning.

5. **Review the plan.** The plan writer proposes the next action, who would own it, what it would cost, how to measure the result and when to stop. If the buyer or delivery route is uncertain, the plan can investigate that question first. The owner can keep all, some or none of the recommendations and research tests, and add feedback to each. A recommendation includes its dependent actions. Preview the selection, then sign once to finish the edition. Execution, spending and publication require separate decisions.

Temporal saves progress at each stage so a run can pause for review and resume after a signed decision. Stages that share a cycle ID can appear in one private HTML or Markdown report.

## Run unattended in a private VM

The VM runs the workflow service, edition scheduler and review service under Docker Compose. A cycle can wait for its owner while the owner's computer is offline. On return, the owner reviews the exact pending decision and signs it on the enrolled device. The next stage uses the signed selection.

Use the [virtual machine bootstrap](deploy/pc2/vm/README.md) and the [container installation and recovery guide](deploy/pc2/containers/README.md). The private v1 profile requires an external context file. It binds each edition to the version it read, and reports an incomplete edition when a required file is missing. Supply provider authentication, trust settings and private context at installation time. Build the image from a reviewed Git commit.

## Start here

The shipped research profile collects 31 feeds. Knowledge brings dated arXiv papers, GPU competitor news and market evidence into the review alongside Livepeer sources. Each finding links to its source and explains its relevance and limits. Choose findings individually and add feedback for the next research cycle. A cycle keeps its original feed list. Collection, source selection and public search run first. The Knowledge workflow appears in Temporal when the desks start. Shared source feedback helps the next search planner choose public research topics. It can search Hacker News, GitHub, Crossref and European public procurement notices. It checks up to three shortlisted sources, shows the passages it could read and records gaps. A software release can support a capability claim. Evidence of a purchase needs a buyer and an actual award or transaction.

You can share individual review comments with future scouts. A selected research lead can become a private test plan with a hypothesis, a source, a check and a reason to stop. Spending and outreach need separate authorization.

In the browser, Knowledge shows the source claims and agent proposals, their citations and your saved choices. Choose **Go to the next stage** to send the accepted facts and the proposals marked **Yes** to Opportunity. Opportunity uses those proposals as research leads and keeps their source checks and your comments. [Review a cycle in the browser](docs/LIVE-RUN.md#confirm-research-stages-from-the-artifact).

To plan incentives from Pendle yield tokens (YTs) held until maturity, put the receiving wallet’s public address in a private file named `yt-receiving-wallet.txt` beside the local runtime configuration. Each new Opportunity checks the wallet on Ethereum and Arbitrum. Only verified proceeds still claimable from matured YTs enter the wallet budget. For open positions the report compares waiting until maturity with claiming earnings accrued so far and keeping the YTs. A read-only simulation checks whether one transaction can cover the open positions. Early claims reduce the payout pending at maturity. If the principal tokens (PTs) are redeemed and the principal is reinvested, newly received YTs start a new term. Opportunity and Plan use the same dated observation. An incomplete check leaves the available total unknown.

- [Review source choices and guide future research](docs/LIVE-RUN.md#review-source-choices-and-give-the-next-run-guidance). Rate what the agents show, check a hunch against sources, or sign a premise for the next Knowledge edition.
- [Run one private cycle](docs/LIVE-RUN.md#current-private-cycle-with-an-external-signer) with signed operator input, agent-drafted proposals and individual human decisions.
- [Grade role outputs in Phoenix](docs/PHOENIX-GRADING.md) and use approved feedback in a later edition.
- [Developer overview and offline demo](docs/OVERVIEW.md) — follow one cycle and try the captioning example using only Python and the included sample data.
- [Native worker guide](docs/TEMPORAL-NEXT.md) — install the locked dependencies, prepare private inputs, submit a signed review and recover a run. The command is `spe-temporal`.
- [Live run guide](docs/LIVE-RUN.md), [truth loop](docs/TRUTH-LOOP.md) and [item review and memory](docs/REVIEW-AND-MEMORY.md) — run a real cycle, tell the runtime what is true, and review items one by one.
- [Demo script](DEMO.md) — a ten-minute walkthrough of a live cycle.
- [Offline wheel builder](scripts/build_offline_wheel.py) — package a committed revision with its Git ID. With the build backend cached, run `python3 scripts/build_offline_wheel.py HEAD --out-dir dist`.

## License

The runtime source is available under [Apache License 2.0](LICENSE). Keep the [upstream attribution](NOTICE) with redistributed copies. Private source records, signed statements and reports stay with the operator.
