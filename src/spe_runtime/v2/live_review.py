"""Prepare a signed decision for one pending stage with an owner-operated Ed25519 signer."""

import argparse
import base64
import json
import os
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryFile
from uuid import uuid4

from ..contracts import digest
from .contracts import Actor, Pin, ReviewReceipt
from .qualified_worker import load_admission, write_immutable
from .receipt_verifier import FINAL_REVIEWER_ROLE, HUMAN_TO_RECEIPT, ConsumptionLedger
from .review_authority import InterruptBinding, SignedReviewReceipt, signed_message
from .runtime_config import ED25519, RuntimeConfig


def unsigned_review(config_path, pending, issuer_name, key_id, decision, *, candidate=None, approved_output=None):
    config = RuntimeConfig.model_validate_json(config_path.read_bytes())
    root = config_path.resolve().parent
    if pending["admission"] not in config.admissions:
        raise ValueError("The request is outside this cycle's admissions")
    manifest = load_admission(root / config.state_dir, pending["admission"])
    binding = InterruptBinding.model_validate(pending["binding"])
    if (binding.task_id, binding.revision_id, binding.operation_id, binding.policy_digest) != (
        manifest.context.task_id,
        manifest.context.revision_id,
        manifest.context.operation_id,
        manifest.policy.sha256,
    ):
        raise ValueError("The review binding differs from the admitted stage")
    verifier = config.trust.verifier(root, ConsumptionLedger())
    issuer = next((i for i in verifier.registry.issuers if i.issuer == issuer_name), None)
    key = next((k for k in issuer.keys if k.key_id == key_id), None) if issuer else None
    now = datetime.now(UTC)
    if (
        not key
        or not key.not_before <= now < key.not_after
        or FINAL_REVIEWER_ROLE not in issuer.roles
        or config.trust.audience not in issuer.audiences
        or issuer_name in verifier.revocations.issuers
        or f"{issuer_name}/{key_id}" in verifier.revocations.keys
    ):
        raise ValueError("The public registry does not currently authorize this reviewer and key")
    subject = Pin.model_validate(pending["subject"])
    if subject.sha256 != binding.artifact_digest:
        raise ValueError("The review subject differs from the pending artifact")
    if manifest.kind == "knowledge":
        parent = manifest.prior_edition
    elif manifest.kind == "opportunity":
        parent = manifest.edition.edition
    else:
        parent = manifest.source.edition
    ident = uuid4().hex
    receipt = ReviewReceipt(
        schema="spe.review.receipt.v1",
        request=Pin(id="stage-review", version="1", sha256=digest(pending["binding"])),
        subject=subject,
        candidate=candidate,
        parent_edition=parent,
        actor=Actor(
            issuer=issuer_name,
            audience=config.trust.audience,
            subject=issuer_name,
            role=FINAL_REVIEWER_ROLE,
            delegation=None,
        ),
        decision=HUMAN_TO_RECEIPT[decision],
        approved_output=subject if decision == "approve" else approved_output,
        issued=now,
        expires=min(
            now + timedelta(seconds=min(issuer.max_ttl_seconds, 1800)),
            key.not_after,
            verifier.revocations.next_update,
        ),
        revocation_version=verifier.revocations.version,
        auth_receipt=ident,
        continuation_id=pending["run"],
    )
    return SignedReviewReceipt(
        schema="spe.review.envelope.v1",
        receipt=receipt,
        binding=binding,
        receipt_id=ident,
        key_id=key_id,
        alg=ED25519,
        signature="unsigned",
    ), verifier


def sign_review(unsigned, verifier, command):
    with TemporaryFile() as message:
        message.write(signed_message(unsigned))
        message.seek(0)
        result = subprocess.run(
            command,
            stdin=message,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=60,
            check=True,
        )
    signed = unsigned.model_copy(
        update={"signature": base64.urlsafe_b64encode(result.stdout).rstrip(b"=").decode()}
    )
    if verifier.verify(signed, unsigned.binding):
        raise ValueError("The signature did not verify against the public registry.")
    return signed


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--pending", type=Path, required=True)
    parser.add_argument("--issuer", required=True)
    parser.add_argument("--key-id", required=True)
    parser.add_argument("--decision", required=True, choices=["approve", "reject"])
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--sign-with", nargs=argparse.REMAINDER, required=True)
    args = parser.parse_args()
    pending = json.loads(args.pending.read_bytes())
    unsigned, verifier = unsigned_review(args.config, pending, args.issuer, args.key_id, args.decision)
    print(
        f"Workflow {pending['workflow']}\nRun {pending['run']}\nArtifact {unsigned.binding.artifact_digest}"
    )
    if input(f"Type {args.decision} to sign this decision: ") != args.decision:
        raise SystemExit("No decision signed.")
    if not args.sign_with or args.out.exists():
        raise SystemExit("Supply a signing command and a new output filename.")
    os.umask(0o077)
    signed = sign_review(unsigned, verifier, args.sign_with)
    write_immutable(args.out, signed.model_dump_json(by_alias=True).encode())
    print(f"Signed envelope: {args.out}. Submit with spe-temporal review.")


if __name__ == "__main__":
    main()
