# Choose what goes into the next report

After collecting public records, run `scripts/review.sh items` and open the local address. You can review the claims and their sources before registering a signing key. Each claim starts pending. You can save your choices and feedback in a private unsigned draft, leave, and come back. The accepted count changes only after the signed stage decision.

1. Choose the claims to accept and the claims to leave out. The bulk controls let you set every item, then change individual choices.
2. Add feedback to any item. Feedback is optional for Yes, No and Pending.
3. When the Knowledge or Opportunity stage is waiting, open `scripts/review.sh items` again. Check the choices and sign the selection when ready. Signing closes this stage. Only the items marked Yes advance. To finish with zero accepted items, explicitly decline them.

If you used a separate runtime to enroll your key, pass `--draft-from /path/to/state/claim-review-draft.json` to `scripts/review.sh items` for Knowledge. Matching suggestions are editable. Recheck claims that changed. A saved draft never authorizes the workflow to advance.

For example, you can keep a release announcement and leave out a demand claim with the comment “Show a customer order first.” You sign once for that stage. Before enrollment, `scripts/review.sh items --cli` displays your unsigned draft. When Knowledge or Opportunity is waiting for a signature, the same command lets you choose and sign in the terminal.

## What your signature approves

An edition is the saved set of facts. Each new edition starts with the previous approved one. If a draft changes a fact and you leave that change out, the previous value stays. Leaving out a new fact keeps it out of the edition.

For Knowledge and Opportunity, keeping every item records **approve**. Leaving anything out records **change** and signs the exact smaller result. Leaving every item out keeps none of the proposed changes. With no new facts, you can approve the empty list of changes.

Only the opportunities you keep can pass to Plan. After you enroll a signer for the web form, run `scripts/review.sh artifact` to review each Plan recommendation and research brief. All Yes approves the Plan. A mix with at least one Yes signs the selected items. With no Yes and at least one No, signing rejects the Plan. All Pending keeps the review open. To approve or reject the whole Plan from the terminal, use `scripts/review.sh approve` or `scripts/review.sh reject`. [Signer setup and artifact review](LIVE-RUN.md)

```mermaid
flowchart TD
    Draft[Proposed claims or opportunities] --> Review[Choose items and add optional comments]
    Review --> Receipt[One signed decision]
    Receipt --> Kept[Kept items go to the next stage]
    Receipt --> Memory[Comments and reasons go into private memory]
    Memory --> Next[Next report shows Your earlier comments]
    classDef owner fill:#ceecd8,stroke:#478660,color:#153d28,stroke-width:2px
    classDef record fill:#e5e9ef,stroke:#64748b,color:#253347
    class Review owner
    class Draft,Receipt,Kept,Memory,Next record
```

## What comes back next time

Signed item comments enter the scoped review history. Unsigned draft comments stay in the draft unless you share them. On the Knowledge review form, **Share this comment with future scouts** makes a comment available to future scouts while keeping its Yes, No or Pending choice. The next run receives signed comments with the item, its source and a fingerprint. A fingerprint is a short code for the value you reviewed. A run keeps the comments it started with, even if it restarts.

Fetching the same public record tomorrow keeps its identity. A new fetch time or different spacing does not make a fact new. A new value from that record appears as a change. A rejected value stays out on a repeat fetch.

An opportunity is compared with earlier proposals using its idea ID, cited evidence, proposal terms, charter, budget and rule text. An unchanged proposal stays out, including one you left out. Changed evidence or terms can bring it back. A new run number alone cannot.

The local review form listens only on `127.0.0.1`. The signer, the receipt and your comments stay in the local workflow. The next run includes your comments in its configured agent requests. If delivery is interrupted, check the report. While the same review is waiting, submitting the same choices reuses its saved signature.
