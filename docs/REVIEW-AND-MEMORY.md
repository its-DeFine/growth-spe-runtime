# Choose what goes into the next report

When a run asks for your decision, run `scripts/review.sh items`. Open the local address it prints. The page shows the new or changed facts, or the opportunities, in the stage waiting for you.

1. Tick each item you want to keep.
2. Give a reason for each item you leave out. You can also comment on an item you keep.
3. Select **Sign and submit this selection**. Wait for **Decision recorded** and the count of items kept.

For example, you can keep a release announcement and leave out a demand claim with the comment “Show a customer order first.” You sign once for that stage. You can make the same choices in the terminal with `scripts/review.sh items --cli`.

## What your signature approves

An edition is the saved set of facts. Each new edition starts with the previous approved one. If a draft changes a fact and you leave that change out, the previous value stays. Leaving out a new fact keeps it out of the edition.

Keeping every item records **approve**. Leaving anything out records **change** and signs the exact smaller result. Leaving every item out keeps none of the proposed changes. With no new facts, you can approve the empty list of changes.

Only the opportunities you keep can pass to the plan. The plan still has its own whole-stage review. Use `scripts/review.sh approve` or `scripts/review.sh reject` for that decision.

```mermaid
flowchart TD
    Draft[New facts or opportunities] --> Review[Tick items and add comments]
    Review --> Receipt[One signed decision]
    Receipt --> Kept[Kept items go to the next stage]
    Receipt --> Memory[Comments and reasons go into private memory]
    Memory --> Next[Next report shows Your earlier comments]
```

## What comes back next time

The next run receives your comments with the item, its source and a fingerprint. A fingerprint is a short code for the value you reviewed. A run keeps the comments it started with, even if it restarts.

Fetching the same public record tomorrow keeps its identity. A new fetch time or different spacing does not make a fact new. A new value from that record appears as a change. A rejected value stays out on a repeat fetch.

An opportunity is compared with earlier proposals using its idea ID, cited evidence, proposal terms, charter, budget and rule text. An unchanged proposal stays out, including one you left out. Changed evidence or terms can bring it back. A new run number alone cannot.

The page listens only on `127.0.0.1`. The signer, the receipt and your comments stay in the local workflow. The next run includes your comments in its configured agent requests. If delivery is interrupted, check the report. While the same review is waiting, submitting the same choices reuses its saved signature.
