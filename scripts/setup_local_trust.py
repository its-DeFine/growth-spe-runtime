"""Create a local owner signing key and the public trust files for a local live run.

The private key goes to ~/.spe-local/<key_id>.pem (mode 0600) and never enters the repo.
The public registry and revocation snapshot go to deploy/local-live/trust/.
Usage: uv run --frozen python scripts/setup_local_trust.py [--issuer owner] [--days 7]
"""
import argparse, base64, json, os, pathlib
from datetime import UTC, datetime, timedelta
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

ap = argparse.ArgumentParser()
ap.add_argument("--issuer", default="owner")
ap.add_argument("--key-id", default="owner-local-1")
ap.add_argument("--audience", default="spe-local-live")
ap.add_argument("--days", type=int, default=7)
a = ap.parse_args()
root = pathlib.Path(__file__).resolve().parent.parent
keydir = pathlib.Path.home() / ".spe-local"; keydir.mkdir(mode=0o700, exist_ok=True)
keyfile = keydir / f"{a.key_id}.pem"
if keyfile.exists():
    private = serialization.load_pem_private_key(keyfile.read_bytes(), None)
else:
    private = Ed25519PrivateKey.generate()
    fd = os.open(keyfile, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    os.write(fd, private.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                       serialization.NoEncryption())); os.close(fd)
public = base64.urlsafe_b64encode(private.public_key().public_bytes_raw()).decode().rstrip("=")
now = datetime.now(UTC)
registry = {"schema": "spe.review.issuers.v1", "version": f"local-{now:%Y%m%dT%H%M%SZ}",
            "issued": (now - timedelta(minutes=1)).isoformat(),
            "issuers": [{"issuer": a.issuer, "roles": ["final-reviewer", "operator"], "audiences": [a.audience],
                         "max_ttl_seconds": 3600,
                         "keys": [{"key_id": a.key_id, "alg": "Ed25519", "public_key": public,
                                   "not_before": (now - timedelta(minutes=1)).isoformat(),
                                   "not_after": (now + timedelta(days=a.days)).isoformat()}]}]}
revocations = {"schema": "spe.review.revocations.v1", "version": registry["version"],
               "issued": registry["issued"], "next_update": (now + timedelta(days=a.days)).isoformat()}
trust = root / "deploy" / "local-live" / "trust"; trust.mkdir(parents=True, exist_ok=True)
(trust / "issuers.json").write_text(json.dumps(registry, indent=2))
(trust / "revocations.json").write_text(json.dumps(revocations, indent=2))
print(f"ISSUER={a.issuer}\nKEY_ID={a.key_id}\nOPERATOR_KEY_REF={keyfile}")
