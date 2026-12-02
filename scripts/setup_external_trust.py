"""Prepare a fresh private runtime for one operator and reviewer using an external Ed25519 key."""

import argparse
import base64
import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from spe_runtime.v2.receipt_verifier import FINAL_REVIEWER_ROLE, OPERATOR_ROLE
from spe_runtime.v2.runtime_config import RuntimeConfig


def executable(value):
    path = Path(value)
    if not path.is_absolute() or not path.is_file() or not os.access(path, os.X_OK):
        raise argparse.ArgumentTypeError("Supply the absolute path of an installed signer executable.")
    return str(path)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runtime-dir", type=Path, required=True, help="A new directory in a trusted location")
    parser.add_argument("--public-key", type=Path, required=True, help="Ed25519 SubjectPublicKeyInfo PEM")
    parser.add_argument("--sign-operator", required=True, type=executable)
    parser.add_argument("--sign-review", required=True, type=executable)
    parser.add_argument("--issuer", default="owner")
    parser.add_argument("--key-id", default="owner-yubikey-1")
    parser.add_argument("--days", type=int, default=7)
    args = parser.parse_args()
    os.umask(0o077)
    if args.sign_operator == args.sign_review or not 1 <= args.days <= 365:
        parser.error("Supply distinct operator and review commands and a validity of 1–365 days.")
    pem = args.public_key.read_bytes()
    if not pem.startswith(b"-----BEGIN PUBLIC KEY-----"):
        parser.error("Supply only a public SubjectPublicKeyInfo PEM.")
    public = serialization.load_pem_public_key(pem)
    if not isinstance(public, Ed25519PublicKey):
        parser.error("The public key must be Ed25519.")
    raw = public.public_bytes_raw()
    now = datetime.now(UTC)
    issued, until = (now - timedelta(minutes=1)).isoformat(), (now + timedelta(days=args.days)).isoformat()
    config = json.loads((Path(__file__).resolve().parents[1] / "deploy/local-live/runtime.json").read_bytes())
    config["review_signer"] = {"issuer": args.issuer, "key_id": args.key_id, "sign_with": [args.sign_review]}
    config["truth"].update(operator=args.issuer, key_id=args.key_id, sign_with=[args.sign_operator])
    RuntimeConfig.model_validate_json(json.dumps(config))
    version = now.strftime("external-%Y%m%dT%H%M%SZ")
    registry = {"schema": "spe.review.issuers.v1", "version": version, "issued": issued,
                "issuers": [{"issuer": args.issuer, "roles": [FINAL_REVIEWER_ROLE, OPERATOR_ROLE],
                             "audiences": [config["trust"]["audience"]], "max_ttl_seconds": 3600,
                             "keys": [{"key_id": args.key_id, "alg": "Ed25519", "not_before": issued,
                                       "not_after": until, "public_key": base64.urlsafe_b64encode(raw).decode().rstrip("=")}]}]}
    revocations = {"schema": "spe.review.revocations.v1", "version": version, "issued": issued, "next_update": until}
    root = args.runtime_dir.expanduser().resolve()
    try:
        root.mkdir(mode=0o700)
    except FileExistsError:
        parser.error("The runtime directory already exists. Existing trust and history cannot be overwritten.")
    (root / "trust").mkdir(mode=0o700)
    for relative, body in ((config["trust"]["registry"], registry), (config["trust"]["revocations"], revocations),
                           ("runtime.json", config)):
        (root / relative).write_text(json.dumps(body, indent=2) + "\n")
    print(f"Runtime configuration: {root / 'runtime.json'}\nPublic trust expires: {until}")


if __name__ == "__main__":
    main()
