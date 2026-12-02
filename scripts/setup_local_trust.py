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
ap.add_argument("--artifact-click", action="store_true", help="Set up browser confirmation for the local research cycle")
a = ap.parse_args()
root = pathlib.Path(__file__).resolve().parent.parent
deployment = root / "deploy" / "local-live"
if a.artifact_click:
    from spe_runtime.v2.review_continue import has_enrolled_signer
    from spe_runtime.v2.run_report import replace_file
    from spe_runtime.v2.runtime_config import RuntimeConfig

    config = json.loads((deployment / "runtime.json").read_bytes())
    if a.key_id != "owner-local-1" or a.issuer != config["truth"]["operator"] or a.audience != config["trust"]["audience"]:
        ap.error("Browser confirmation uses the configured local operator and the owner-local-1 software signer.")
    signer = [str(root / "scripts" / "sign_local.sh")]
    config["review_signer"] = {"issuer": a.issuer, "key_id": a.key_id, "sign_with": signer}
    config["truth"] = {**config["truth"], "key_id": a.key_id, "sign_with": signer}
    config["trust"].update(registry="trust/artifact-click/issuers.json", revocations="trust/artifact-click/revocations.json")
    RuntimeConfig.model_validate_json(json.dumps(config))
    browser_runtime = deployment / "artifact-click.json"
    if browser_runtime.exists():
        installed = RuntimeConfig.model_validate_json(browser_runtime.read_bytes())
        if (not installed.review_signer or installed.review_signer.issuer != a.issuer
                or installed.review_signer.key_id != a.key_id or installed.review_signer.sign_with != tuple(signer)
                or not has_enrolled_signer(browser_runtime)):
            ap.error("Existing browser approval settings need review. The saved configuration and trust files were preserved.")
        print("Browser confirmation is already configured. Resume with scripts/review.sh artifact.")
        raise SystemExit(0)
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
trust = deployment / "trust"
if a.artifact_click:
    trust = trust / "artifact-click"
trust.mkdir(mode=0o700, parents=True, exist_ok=True)
if a.artifact_click:
    replace_file(trust / "issuers.json", json.dumps(registry, indent=2))
    replace_file(trust / "revocations.json", json.dumps(revocations, indent=2))
    replace_file(deployment / "artifact-click.json", json.dumps(config, indent=2) + "\n")
else:
    (trust / "issuers.json").write_text(json.dumps(registry, indent=2))
    (trust / "revocations.json").write_text(json.dumps(revocations, indent=2))
print(f"ISSUER={a.issuer}\nKEY_ID={a.key_id}\nOPERATOR_KEY_REF={keyfile}")
