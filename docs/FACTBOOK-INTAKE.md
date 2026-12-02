# Add to the fact book

Use the form to put a fact, correction or priority in the local inbox. You can read the signed record before you save it. The daily Knowledge run reads the inbox when it prepares a new edition of the fact book.

## Start the form

Use the private runtime setup for your fact book. Its **Knowledge admission** is a file that names the edition to read, the permitted operators and the signing policy. Its ID is the file’s SHA-256 digest. Choose a configured Knowledge admission that points to the approved edition you want to use. New corrections and priorities use the facts and goals in that edition.

From the checkout, set `RUNTIME_CONFIG` to the private configuration that lists the selected admission. For a running cycle, this is `active.json` beside `runtime.json`. Set `OPERATOR_INBOX` to the directory that daily intake reads. If you configured `truth.inbox`, resolve its path relative to that configuration file. Use the operator ID from the admission and the key ID from the operator’s public key registry.

```sh
uv run --frozen python -m spe_runtime.v2.factbook_form \
  --config "$RUNTIME_CONFIG" \
  --admission "$KNOWLEDGE_ADMISSION_SHA256" \
  --inbox "$OPERATOR_INBOX" \
  --operator "$OPERATOR_ID" \
  --key-id "$OPERATOR_KEY_ID" \
  --sign-with openssl pkeyutl -sign -rawin -in /dev/stdin -inkey "$OPERATOR_KEY_REF"
```

The example uses OpenSSL 3 or later on macOS or Linux. `OPERATOR_KEY_REF` is the existing local key path or key reference that your OpenSSL signer can use. Keep the key with its signer. If you use another local signing program, replace everything after `--sign-with` with that command. It must read the receipt bytes from standard input and return a raw, 64-byte Ed25519 signature on standard output. The form checks that signature against the runtime’s public registry.

Open the private `http://127.0.0.1:…/` link printed in the terminal. Use the full link. It works only while this form is running. Press Control-C in that terminal to stop it. A submitted record stays in the inbox. An unsubmitted preview is lost.

## Try one fact

Suppose you tested the reference encoder and saw it produce AV1 video.

1. Choose **World** and **Fact**, then **Continue**.
2. Enter **The reference encoder produced AV1 video in our local test.** Choose **technology / video (text)**. Leave **Value** blank to use your sentence.
3. In **Source URL or note**, enter **Local encoder test, 1 December 2026**. The **Freshness class** shows **30 days**. This is how long the fact book treats a World observation as current. The catalogue sets the window for each field. Livepeer currently uses 3 days and SPE uses 7.
4. Select **Preview signed record**. Check your words, source and field. The record also contains the signature and its expiry time. You can still leave without saving the entry.
5. Select **Submit to inbox**. **Saved to the inbox** gives you a statement ID. Submitting the same preview twice keeps one file.

For a **correction**, select the view and choose the existing fact to retract. Enter the replacement statement and source. The form keeps the original field and shows the old fact’s ID in the preview. For a numeric or address field, enter the exact replacement in **Value**.

For a **priority**, choose **SPE**. Give each goal you want to rank a different number, with 1 first. A blank rank leaves that goal outside the new order. The preview shows the ordered goal IDs. The selected edition must already contain those goals.

## What happens in the daily cycle

1. The Knowledge worker starts with the inbox records in its admission. When the truth inbox is configured, it also takes a snapshot of that inbox and approved proposals at the first start of the workflow. A retry uses the same snapshot.
2. Intake checks the signature, operator, permitted field, value and receipt expiry. Ordinary structured facts need a valid receipt at the intake cutoff. For a free-form truth or charter update, intake can also use the recorded time when the signed statement was verified and saved. A preview alone has no submission record. An accepted fact is marked **operator-stated**. The source URL or note stays in the signed statement. The form does not fetch that URL.
3. The run builds a new edition for review. A correction marks the old fact as retracted in the new edition. A priority changes the order of the existing SPE goals. The previous edition keeps its history.

An inbox receipt confirms the local save. Edition review is a later step. If intake reports an expired signature, check whether an earlier run accepted the statement before making a fresh preview. To select facts from a newer approved edition, restart the form with its admission.

This command tests the full path with a temporary edition and a test signer.

```sh
uv run --frozen pytest -q tests_temporal/test_factbook_form.py -k form_to_temporary_fact_book_edition
```
