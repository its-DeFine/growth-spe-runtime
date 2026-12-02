# Grade role work in Phoenix

SPE can send a bounded excerpt of a completed role's inputs and result to an explicitly selected private Phoenix project. A later edition can give a matching role feedback on that work. A grade supplies advice. Stage approval, spending permissions and model limits still come from the normal signed and metered workflow.

## Enable a project

1. Start a private Phoenix deployment. Create a named project for this SPE deployment. Keep its access limited to the intended reviewers. Phoenix 22.1.0 supports the REST endpoints used below.
2. For human review, create two categorical annotation configurations in Phoenix. Name them **SPE grounding v1** and **SPE task fit v1**. These display names have no periods because Phoenix 22.1.0 uses them as form keys. Give each configuration three labeled choices, for example **Unmet** (0), **Partially met** (0.5) and **Met** (1). Assign both configurations to this project. Phoenix also supports creating them through `POST /v1/annotation_configs` and assigning each with `PUT /v1/projects/{project}/annotation_configs/{config}`. A fresh project can show only its global feedback label until the two rubric configurations are assigned.
3. Add this block to the private runtime configuration before starting a new edition. Choose `human` for a reviewer using Phoenix. Choose `agent` for an independent metered model review. The agent is the default if the profile is explicitly enabled and the grader field is omitted. Omitting the whole block, or setting `enabled` to false, disables the connector.

```json
{
  "phoenix_grading": {
    "enabled": true,
    "content": "review_text",
    "endpoint": "http://127.0.0.1:6006",
    "project": "museum-review",
    "grader": "human"
  }
}
```

Use an HTTPS endpoint for a remote server. Plain HTTP is supported for loopback and the private Compose service named `phoenix`. With authentication, set `api_key_ref` to the name of an environment variable supplied privately to the runtime. Keep the key value out of the configuration. Ordinary telemetry export and this explicit review-text connector use separate settings.

## Inspect and grade one result

Open the exact project trace for the role. The work span shows the task, a bounded selection of supplied source or candidate text, and the corresponding result. For example, an excerpt might report that one of two lenses fogged. A finding that both lenses passed merits a different grounding score from a finding that preserves the failure.

Open **Annotate this span**. Under **SPE grounding v1** or **SPE task fit v1**, choose a scored label. Select **Explain**, enter a short explanation in plain language and select **Save**. Grounding measures support from the supplied material. Task fit measures whether the result delivers what the role was asked to produce. Score **0** for unsupported or unmet, **0.5** for partial, and **1** for supported or met. Phoenix's native human annotations are read directly. Their span and annotation IDs preserve their provenance. A human explanation needs no JSON, special identifier, copied quote or metadata.

The internal rubric remains `spe.role-quality.v1`. Agent annotations use `spe.role-quality.v1.grounding` and `spe.role-quality.v1.task_fit`.

In agent mode a separate rubric evaluator reads the same verified packet. Each agent criterion includes a reason, an exact quote from the result and one suggested improvement. The evaluator uses the existing qualified provider ledger and spending bounds. An evaluation with insufficient admissible source text or result text remains ungraded.

## What travels and when

The connector includes only selected named review fields. The input includes a bounded task and up to 6,000 characters of evidence. The result excerpt also has a 6,000-character limit. The connector omits the full provider prompt and response. Selected text can still contain private names, business ideas or other sensitive information. Use the named project and access policy appropriate for those records.

A completed actor reply is recorded locally with the project, edition, scope, stage, role, selected grader and exact input/output hashes. The transport posts one deterministic span to the official Phoenix project API, then reads the exact span back. Agent annotations also require matching native readback. The following edition snapshots verified feedback available before it starts from earlier work in the same project, scope, stage and role. Changing the grader applies to new work. For example, a desk analyst's previous human feedback follows that analyst when you switch new work to agent grading. Each grade keeps its original human or agent attribution. Already frozen editions keep their existing feedback.

To calibrate the agent judge, optionally set `phoenix_grading.calibration` in the private configuration. Copy the `scope` from the original Phoenix work span's `spe.scope` attribute, then supply the same `stage`, `role`, `rubric` (`spe.role-quality.v1`), `criterion` (`grounding` or `task_fit`), numeric `score` and human `reason`. The judge uses the example as scoring guidance only when scope, stage and role match. The role's earlier feedback and the judge's optional calibration are both advice. Neither authorizes an action.

Inspect saved work after a transient Phoenix outage with the same private runtime configuration. This command retries retained spans and already recorded agent annotations using their original IDs. It does not run the evaluator to generate missing grades.

```sh
python -m spe_runtime.v2.phoenix_grading sync --config /path/to/private/runtime.json
```

Already-published spans are verified by ID and content. A missing project, conflicting project identity, invalid or unavailable annotation, or mismatched output prevents a verified grade. A saved span awaiting human input remains ungraded until a reviewer records a decision. You can inspect the published span and its saved annotations in Phoenix without enabling general OpenTelemetry export.

[Phoenix REST API](https://arize.com/docs/phoenix/sdk-api-reference/rest-api/overview) · [Phoenix span annotations](https://arize-phoenix.readthedocs.io/projects/client/api/spans.html)
