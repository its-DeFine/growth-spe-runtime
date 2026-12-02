"""Continue a saved cycle through its owner review forms or foreground terminal."""

import argparse
import asyncio
import json
import os
import signal
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

from temporalio.client import WorkflowExecutionStatus
from temporalio.exceptions import TemporalError
from temporalio.service import RPCError

from . import live_cycle, notebook_premise
from .live_inputs import knowledge_context
from .qualified_worker import Runtime
from .receipt_verifier import FINAL_REVIEWER_ROLE, OPERATOR_ROLE
from .research_notebook import Notebook
from .review_form import current_review, require_artifact_signer
from .runtime_config import RuntimeConfig, parse_private_document
from .truth_loop import scope_of


def config_at(path):
    return parse_private_document(path.read_bytes(), RuntimeConfig.model_validate_json, "runtime configuration")


def has_enrolled_signer(path):
    """Check the configured signing identities using only the public trust files."""
    try:
        path = Path(path).resolve()
        config = config_at(path)
        if not config.truth or not config.review_signer:
            return False
        for role, name, key_id in (
            (OPERATOR_ROLE, config.truth.operator, config.truth.key_id),
            (FINAL_REVIEWER_ROLE, config.review_signer.issuer, config.review_signer.key_id),
        ):
            verifier = config.trust.verifier(path.parent, None, role=role)
            now = verifier.clock()
            if (name in verifier.revocations.issuers or f"{name}/{key_id}" in verifier.revocations.keys
                    or not any(issuer.issuer == name and role in issuer.roles and config.trust.audience in issuer.audiences
                               and any(key.key_id == key_id and key.not_before <= now < key.not_after
                                       for key in issuer.keys) for issuer in verifier.registry.issuers)):
                return False
        return True
    except (OSError, ValueError):
        return False


class ForegroundReview:
    def __init__(self, preview, signing, expected_cycle=None, *, artifact_click=False):
        self.artifact_click = artifact_click
        self.preview, self.signing = preview.resolve(), signing.resolve()
        source = config_at(self.preview)
        if not has_enrolled_signer(self.signing):
            raise ValueError("Complete the owner signing-key setup for this review, then continue again.")
        self.config = config_at(self.signing)
        if self.artifact_click:
            require_artifact_signer(self.config)
        self.state = (self.signing.parent / self.config.state_dir).resolve()
        if (self.state != (self.preview.parent / source.state_dir).resolve() or not source.truth
                or source.truth.operator != self.config.truth.operator
                or source.trust.audience != self.config.trust.audience or source.server != self.config.server):
            raise ValueError("The signing runtime must use this preview's state, operator, audience and server.")
        self.cycle = expected_cycle or self.current()["cycle"]

    def current(self):
        return json.loads((self.state / "current.json").read_bytes())

    def check_cycle(self, current):
        if current["cycle"] != self.cycle:
            raise ValueError("The reviewed cycle has changed. Reopen its current preview.")
        if current.get("finished"):
            raise ValueError("This reviewed cycle has finished.")
        started = datetime.fromisoformat(current["started"])
        if not current.get("stages") and datetime.now(UTC) >= started + timedelta(days=1):
            raise ValueError("This unsigned intake has expired. Collect and review a fresh cycle before continuing.")

    def preparing(self, kind):
        if self.artifact_click:
            live_cycle.save(self.state / "artifact-review.json", {"cycle": self.cycle, "stage": kind, "url": None})

    def prepare(self, current):
        # Called with the runner lease held. A second runner cannot freeze the inbox during signing.
        self.check_cycle(current)
        if self.artifact_click:
            # A stage decision covers the admitted edition. Prepared notebook premises need their own consent.
            stages = current.get("stages", {})
            self.preparing(next((kind for kind in ("plan", "opportunity") if kind in stages), "knowledge"))
            return
        context = knowledge_context(self.cycle, datetime.fromisoformat(current["started"]))
        notebook = Notebook(self.state, scope_of(self.config.server.namespace, context))
        notes = notebook.read()["notes"]
        pending = [key for key, note in notes.items() if note["mode"] == "premise" and not note.get("receipt_key")]
        if current.get("stages"):
            if pending:
                print("Knowledge already has its inputs. New premises can enter a later cycle.", flush=True)
            return
        local = sum(note["mode"] == "local" for note in notes.values())
        shared = sum(note["mode"] == "context" for note in notes.values())
        print(f"Private local notes: {local}. Shared as context: {shared}. Owner premises to sign: {len(pending)}.",
              flush=True)
        for key in pending:
            notebook_premise.main([key, "--notebook-config", str(self.preview), "--config", str(self.signing)])
        self.check_cycle(self.current())

    async def gate(self, kind, pending_path, handle):
        args = ["--config", str(self.signing.with_name("active.json")), "--pending", str(pending_path)]
        args.extend(("--artifact-click", "--open") if self.artifact_click else ("--cli",))

        async def command(action):
            child = await asyncio.create_subprocess_exec(
                sys.executable, "-m", "spe_runtime.v2.review_form", "--action", action, *args,
            )
            try:
                if await child.wait():
                    raise ValueError("The signed review could not finish. Reopen the current review to resume.")
            finally:
                if child.returncode is None:
                    # Let the form remove its private link before releasing the lease.
                    child.send_signal(signal.SIGINT if self.artifact_click else signal.SIGTERM)
                    await child.wait()

        action = "items"
        if kind == "plan" and not self.artifact_click:
            await command("show")
            action = await asyncio.to_thread(input, "Type approve or reject to review that Plan decision, "
                                                    "or Enter to leave it waiting: ")
            if action not in ("approve", "reject"):
                raise ValueError("Plan is waiting for your decision.")
        await command(action)
        if (await handle.describe()).status != WorkflowExecutionStatus.COMPLETED:
            raise ValueError("The stage is still waiting for your decision. Continue again to resume.")

    async def run(self):
        try:
            await live_cycle.run_cycle(self.signing, owner_review=self)
        except live_cycle.RunnerBusy:
            if self.artifact_click:
                raise ValueError("A runner already owns this cycle. Use the current review artifact.") from None
            current = self.current()
            self.check_cycle(current)
            active = self.signing.with_name("active.json")
            if not current.get("stages") or not active.is_file():
                raise ValueError("The existing runner is preparing this cycle. Continue when its review is ready.") from None
            runtime = Runtime(active)
            if (runtime.config.review_signer != self.config.review_signer or runtime.config.truth != self.config.truth
                    or runtime.config.trust != self.config.trust or runtime.config.server != self.config.server
                    or runtime.state.resolve() != self.state):
                raise ValueError("The waiting stage belongs to a different signing runtime.")
            try:
                path, pending = current_review(runtime, None)
            except FileNotFoundError:
                raise ValueError("The existing runner is preparing this cycle. Continue when its review is ready.") from None
            client = await self.config.server.connect()
            handle = client.get_workflow_handle(pending["workflow"], run_id=pending["run"])
            await self.gate(runtime.admissions[pending["admission"]].kind, path, handle)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True, help="Configuration for the preview you reviewed")
    parser.add_argument("--signing-config", type=Path, required=True, help="Enrolled runtime bound to that state")
    parser.add_argument("--cycle", help="Require this exact saved cycle")
    parser.add_argument("--artifact-click", action="store_true", help="Open each bound review in the browser")
    args = parser.parse_args(argv)
    os.umask(0o077)
    try:
        if not args.artifact_click and (not sys.stdin.isatty() or not sys.stderr.isatty()
                or os.ttyname(sys.stdin.fileno()) != os.ttyname(sys.stderr.fileno())
                or os.tcgetpgrp(sys.stdin.fileno()) != os.getpgrp()):
            raise ValueError("Open Continue in your trusted foreground terminal.")
        review = ForegroundReview(args.config, args.signing_config, args.cycle, artifact_click=args.artifact_click)
        asyncio.run(review.run())
    except (KeyboardInterrupt, EOFError):
        parser.exit(1, "Review closed. Continue again to resume this saved cycle.\n")
    except (OSError, KeyError, ValueError, RuntimeError, TemporalError, RPCError) as exc:
        parser.exit(1, f"Review unavailable: {exc}\n")


if __name__ == "__main__":
    main()
