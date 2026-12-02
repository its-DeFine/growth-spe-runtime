# Choose what goes into the next report

After collecting public records, run `scripts/review.sh items` and open the local address. You can review the claims and their sources before registering a signing key. Each claim starts pending. You can save your choices and feedback in a private unsigned draft, leave, and come back. The accepted count changes only after the signed stage decision.

1. Choose the claims to accept and the claims to leave out. The bulk controls let you set every item, then change individual choices.
2. Add feedback to any item. Feedback is optional for both choices.
3. When the Knowledge or Opportunity stage is waiting, open `scripts/review.sh items` again. Check the choices and sign the selection when ready. You can decide some items now and leave others pending for a later review. To finish with zero accepted items, explicitly decline them.

If you used a separate runtime to enroll your key, pass `--draft-from /path/to/state/claim-review-draft.json` to `scripts/review.sh items` for Knowledge. Matching suggestions are editable. Recheck claims that changed. A saved draft never authorizes the workflow to advance.

For example, you can keep a release announcement and leave out a demand claim with the comment “Show a customer order first.” You sign once for that stage. You can make the same choices in the terminal with `scripts/review.sh items --cli`.

## What your signature approves

An edition is the saved set of facts. Each new edition starts with the previous approved one. If a draft changes a fact and you leave that change out, the previous value stays. Leaving out a new fact keeps it out of the edition.

Keeping every item records **approve**. Leaving anything out records **change** and signs the exact smaller result. Leaving every item out keeps none of the proposed changes. With no new facts, you can approve the empty list of changes.

Only the opportunities you keep can pass to the plan. The plan still has its own whole-stage review. Use `scripts/review.sh approve` or `scripts/review.sh reject` for that decision.

```mermaid
flowchart TD
    Draft[Proposed claims or opportunities] --> Review[Choose items and add optional comments]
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
