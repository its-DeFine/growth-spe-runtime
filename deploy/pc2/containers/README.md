# Run SPE in a private Linux guest

The guest runs three containers. Temporal stores workflow history on disk. The cadence worker registers one Temporal schedule and resumes the current cycle. The review service opens the current stage and accepts independently signed decisions. First installation creates the schedule paused. Docker retries a failed process up to three times. The systemd unit starts the stack when the guest boots or Docker restarts. The guest can wait for review while the owner's computer is offline.

Use a dedicated Linux/amd64 VM with Docker Engine, the Docker Compose plugin and systemd. The services share the guest's host network because the runtime's authenticated deployment boundary is the private guest and its local-dev mode requires a literal loopback address. The gRPC, Temporal UI and review listeners bind to 127.0.0.1. Access to the guest shell, Docker and its files is privileged. Keep the guest and its service ports off public networks.

## Build the release

From a reviewed checkout, build the exact release. This command reads the named regular files in `runtime-files.txt` and the named build inputs from the specified commit. Untracked files and adjacent runtime directories stay outside the Docker build context. A Dockerfile-specific ignore file rejects direct builds from the full working checkout.

```sh
release=$(git rev-parse HEAD)
python3 deploy/pc2/containers/build.py "$release"
docker image inspect "spe-runtime:$release" --format '{{.Id}} {{index .Config.Labels "org.opencontainers.image.revision"}}'
```

For a guest without a checkout, run `python3 deploy/pc2/containers/build.py "$release" --archive context.tar` from the checkout root on the build machine. Transfer the archive through the authorized private guest route. Run the printed Docker build command inside the guest with the same commit. The archive contains only image build inputs. Install the Compose, systemd and helper files separately from the same reviewed revision.

Python and Temporal use digest-pinned official images. The build installs deployment dependencies from the PyPI hashes in `uv.lock` using the pinned uv image. It checks the upstream SHA-256 of the Linux Codex CLI archive and verifies the existing provider adapter's CLI options before tagging the image. The build needs outbound access to the pinned registries and package hosts. [Python image](https://hub.docker.com/_/python), [uv images](https://docs.astral.sh/uv/guides/integration/docker/), [Temporal CLI](https://github.com/temporalio/cli/releases/tag/v1.10.1), [Codex CLI](https://github.com/openai/codex/releases/tag/rust-v0.173.0).

## Prepare private storage

On the guest, create these directories for a fresh installation. To recover an existing deployment, preserve its existing data and ownership.

```sh
install -d -m 0700 /var/lib/spe-deployment
cd /var/lib/spe-deployment
install -d -m 0700 -o 10001 -g 10001 runtime runtime/state provider
install -d -m 0700 -o 10002 -g 10002 temporal
install -d -m 0750 -o root -g 10001 config private trust
```

| Guest input | Container path | Purpose |
| --- | --- | --- |
| `config/runtime.json` | `/var/lib/spe/runtime.json` | Owner-approved runtime settings. Mount read-only and grant UID 10001 read access. The worker writes `/var/lib/spe/active.json` on the durable `runtime/` mount. |
| `private/context.json` | `/etc/spe/private/context.json` | Required private packet. Own it as UID 10001, mode 0400 or 0600. Only the cadence service mounts this input. |
| `trust/` | `/etc/spe/trust/` | Public issuer keys and current revocations. Keep the owner signer on its enrolled device. |
| `runtime/state/` | `/var/lib/spe/state/` | Private decisions, journals, reports, review access and saved cycle inputs. Keep the directory at 0700. |
| `provider/` | `/var/lib/spe-provider/` | Dedicated Codex home for an authorized guest subscription identity. Only the cadence worker mounts it. |
| `temporal/` | `/data/` | Temporal's persistent SQLite database and associated files. |

Use `server.address = "127.0.0.1:7233"`, `server.auth = "local-dev"`, `server.namespace = "default"`, and `temporal_ui_base = "http://127.0.0.1:8233"` in the private configuration. Set `state_dir = "/var/lib/spe/state"`, `private_context_file = "/etc/spe/private/context.json"`, and absolute `trust.registry` and `trust.revocations` paths under `/etc/spe/trust/`. Retain the approved queue, trust audience, model routing, budget limits and feedback scope. The cadence worker requests the private v1 profile. Supply only authorized private inputs. The runtime identifies a missing packet as incomplete when the cycle starts.

Only the owner or existing credential custodian may enroll the guest's dedicated provider identity. If the native provider transport is Codex, its non-secret status check is `docker compose exec -T cadence codex login status`. Service startup and registration do not need a model call. Leave a new schedule paused until authorization, trust, budget and any unresolved predecessor calls have been reconciled.

## Follow an edition in Temporal

Open **Workflows**, select the edition clock execution, and open **Event History**. Each `spe.edition-update.v2` signal carries a plain-English update in **Input**. Expand the row to read the full sentence. While the activity runs, **Heartbeat Details** shows its current work. The corresponding `spe.workload` execution shows the individual stage activities. A completed Knowledge stage can belong to an edition that is still running Opportunity.

Set `budget.edition_tokens` in the private runtime configuration to share a token limit across intake, Knowledge, Opportunity and Plan. Set `stage_tokens` to the same value when any one stage may use the remaining pool. The monthly limit also applies. A held estimate covers an unmeasured call until its usage is reconciled.

An operator can enroll an edition in a rule for completed subscription replies after the owner approves it. A reply can exceed its output limit if its input stays within its limit and its measured total fits the original token reservation. SPE keeps the original refusal and counts the full usage once. The ordinary review still checks each idea. To enroll the owner-selected edition from the prepared Compose environment, run the following command with its cycle ID in `cycle`.

```sh
docker compose exec -T cadence python -m spe_runtime.v2.edition_budget accept-measured-output --config /var/lib/spe/active.json --cycle "$cycle"
```

An owner can also authorize bounded recovery for this and later editions on the same subscription installation. From the prepared Compose environment, use the active cycle to enroll the installation once.

```sh
docker compose exec -T cadence python -m spe_runtime.v2.edition_budget enroll-supervisor --config /var/lib/spe/active.json --cycle "$cycle"
```

When a model step hits a supported limit, open the stage workflow in Temporal and inspect the result of `spe.supervise-model-step.v1`. It records the reason for the decision. For a request stopped before dispatch, the supervisor can allow the exact input size within the original hard limits. For an eligible reply with measured usage, the step can use the saved reply. Approval allows one continuation of that step. An uncertain earlier call needs owner reconciliation. Edition and monthly caps and the signed stage reviews still apply.

The Knowledge desks and Opportunity scouts can work independently. Synthesis waits for their results. Each owner review waits for a signed decision before the next stage can use the selected output. If a scout times out before returning a result, the history records the interruption and how many replies arrived.

## Install managed startup

Run the installation as guest administrator. Set `release` to the exact image's Git commit. Run these commands from the release's containers directory.

```sh
install -d -m 0755 /opt/spe/containers /etc/spe-stack /usr/local/lib/spe
install -m 0644 compose.yaml /opt/spe/containers/
install -m 0755 review-request /usr/local/lib/spe/review-request
install -m 0644 spe-runtime.service /etc/systemd/system/spe-runtime.service
printf 'SPE_IMAGE=spe-runtime:%s\n' "$release" > /etc/spe-stack/compose.env
cd /opt/spe/containers
export COMPOSE_ENV_FILES=/etc/spe-stack/compose.env
docker image inspect "spe-runtime:$release" --format '{{.Id}} {{index .Config.Labels "org.opencontainers.image.revision"}}'
docker compose config --services
docker compose pull temporal
systemctl daemon-reload
systemctl enable --now docker.service spe-runtime.service
docker compose ps
docker compose exec -T temporal temporal schedule list
```

Use the owner's approved private review route. Its bookmark is stored in `runtime/state/guest-review.url` with mode 0600. Keep this access link out of logs and chat. The guest wrapper `/usr/local/lib/spe/review-request` exchanges an unsigned request or signed response with the review container through private standard input/output. The worker waits at the owner's decision gate across client disconnects and process restarts.

Temporal checks each day at 17:00 UTC. An edition is eligible every third day from the first edition date. Set `schedule` to `<server.task_queue>-cadence-v1` using the queue name in the private configuration. Inspect it in the prepared Compose environment before changing its state.

```sh
docker compose exec -T temporal temporal schedule describe --schedule-id "$schedule" -o json
```

Use the approved operating decision to resume the schedule with `temporal schedule toggle --schedule-id "$schedule" --unpause --reason 'operator release'` inside the temporal container. A running owner gate and uncertain provider accounting remain part of the durable state.

## Stop, restore or roll back

1. Use `systemctl stop spe-runtime` to quiesce the guest services. Back up the complete deployment root and its private inputs through the approved encrypted storage route. Verify restored file ownership and preserve the Temporal database with the application's ledgers, reports, inbox and state from the same stop.
2. A guest reboot starts Docker and the systemd unit. For a release change, install the matching generic service files, select the reviewed image tag in `/etc/spe-stack/compose.env`, and start the unit. If you replace the host's `config/runtime.json` atomically while the stack is running, use `docker compose up -d --no-deps --force-recreate cadence review` in the prepared Compose environment to mount the new file.
3. Check the image ID, the schedule's original ID, paused state, running workflow IDs and the current review. An open decision must still point to the same run and artifact. Reconcile any unresolved provider call before authorizing another. Restore a prior binary with its pinned image tag only after checking persisted-state compatibility. Preserve all later owner decisions and real usage records.

For a separate rehearsal on the same guest, set a distinct Compose project name, private data root, runtime task queue and port assignments (`SPE_TEMPORAL_PORT`, `SPE_TEMPORAL_UI_PORT`, `SPE_REVIEW_PORT`); match those ports in its private config. Pass `--address "127.0.0.1:$SPE_TEMPORAL_PORT"` to Temporal CLI commands in the rehearsal. Use the rehearsal’s Compose project for review requests. The installed systemd unit and review wrapper select the managed stack. Give the rehearsal its own Temporal database, test trust, synthetic context, state and provider directory. Leave the real deployment's ownership and history intact.
