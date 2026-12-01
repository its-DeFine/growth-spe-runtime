"""Concrete Phoenix REST observation sink, using existing deployment-owned credential files.

The library outbox remains the producer. This sink never invokes a business graph.
No arbitrary source text/reference answers are exported. Requires one host writer.
"""

import json
import os
import re
import stat
from urllib.parse import quote, urlsplit

import httpx

from .contracts import canonical, digest


def read_private(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise PermissionError("private same-owner configuration required")
        if info.st_size > 16384:
            raise ValueError("configuration too large")
        return os.read(fd, 16385).decode().strip()
    finally:
        os.close(fd)


class PhoenixHTTP:
    def __init__(self, client, endpoint, token_provider):
        u = urlsplit(endpoint)
        if (
            u.scheme not in {"http", "https"}
            or not u.hostname
            or u.username
            or u.password
            or u.query
            or u.fragment
            or u.path not in {"", "/"}
        ):
            raise ValueError("deployment-owned receiver origin required")
        self.client, self.endpoint, self.token_provider = client, endpoint.rstrip("/"), token_provider

    @classmethod
    def from_environment(cls, client):
        # Exact existing agent-platform workflow credential-file contract. No key copying.
        endpoint_path = os.environ.get("GOAL_DATASET_ENDPOINT_FILE")
        token_path = os.environ.get("GOAL_DATASET_TOKEN_FILE")
        if not endpoint_path or not token_path:
            raise PermissionError("native dataset credential-file route unavailable")
        endpoint = read_private(endpoint_path)

        def token():
            if read_private(endpoint_path) != endpoint:
                raise PermissionError("receiver changed; requalify before delivery")
            return read_private(token_path)

        return cls(client, endpoint, token)

    def request(self, method, path, *, params=None, body=None):
        if method not in {"GET", "POST"} or not path.startswith("/v1/datasets") or ".." in path:
            raise ValueError("dataset-only transport")
        token = self.token_provider()
        if not token or any(c in token for c in "\r\n"):
            raise PermissionError("receiver authorization absent")
        try:
            with self.client.stream(
                method,
                self.endpoint + path,
                params=params,
                json=body,
                headers={"Authorization": "Bearer " + token},
                timeout=5,
                follow_redirects=False,
            ) as r:
                if r.status_code != 200:
                    raise RuntimeError(f"receiver HTTP {r.status_code}")
                raw = bytearray()
                for chunk in r.iter_bytes():
                    raw.extend(chunk)
                    if len(raw) > 2_000_000:
                        raise ValueError("receiver readback too large; rotate bounded dataset")
                return json.loads(raw)
        except httpx.HTTPError:
            raise ConnectionError("receiver transport uncertain") from None


def validate_observation(payload):
    expected = {
        "schema",
        "workflow_version",
        "task_id",
        "revision_id",
        "stage",
        "observed_at",
        "trace_id",
        "span_id",
        "input",
        "observation",
        "reference",
        "reference_origin",
        "privacy",
        "training_permitted",
    }
    if set(payload) != expected or payload["schema"] != "spe.observation.v1":
        raise ValueError("allowlisted observation schema required")
    if (
        payload["reference"] is not None
        or payload["reference_origin"] != "unlabelled"
        or payload["training_permitted"] is not False
        or payload["privacy"] != "allowlisted_metadata_only"
    ):
        raise ValueError("generated observation cannot become reference truth")
    if set(payload["input"]) != {"operation_digest"}:
        raise ValueError("metadata-only input required")
    obs = payload["observation"]
    if set(obs) != {"artifact_digest", "model_tokens", "kind", "generated"} or obs["generated"] is not True:
        raise ValueError("metadata-only output required")
    for value in (payload["input"]["operation_digest"], obs["artifact_digest"]):
        if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value):
            raise ValueError("digest required")
    for field in ("workflow_version", "task_id", "revision_id", "stage", "observed_at"):
        if not isinstance(payload[field], str) or not re.fullmatch(
            r"[A-Za-z0-9_.:/+\-]{1,160}", payload[field]
        ):
            raise ValueError("bounded metadata identity required")
    for field, size in (("trace_id", 32), ("span_id", 16)):
        if payload[field] is not None and not re.fullmatch(r"[0-9a-f]{" + str(size) + "}", payload[field]):
            raise ValueError("invalid telemetry ID")
    if (
        type(obs["model_tokens"]) is not int
        or obs["model_tokens"] < 0
        or obs["kind"] not in {"report", "opportunities", "scenarios"}
    ):
        raise ValueError("bounded observation metrics required")


class PhoenixObservationSink:
    """GET reconciliation + one write intent. Ambiguous writes are NEVER retried blindly.

    Stable per-version dataset, not one dataset per observation. At the server's
    bounded all-examples limit rotate by deployment policy; no invented pagination.
    Actual version/node receipts are stored separately from task acceptance.
    """

    def __init__(self, store, http, collection="spe-runtime-observations-v1"):
        if not re.fullmatch(r"spe-runtime-[a-z0-9-]{1,80}", collection):
            raise ValueError("SPE versioned collection required")
        self.store, self.http, self.collection = store, http, collection
        store.db.execute(
            "CREATE TABLE IF NOT EXISTS phoenix_writes(collection TEXT, key TEXT, hash TEXT, state TEXT, receipt TEXT, PRIMARY KEY(collection,key))"
        )
        store.db.commit()

    def _dataset(self):
        result = self.http.request("GET", "/v1/datasets", params={"name": self.collection, "limit": 10})
        if result.get("next_cursor"):
            raise ValueError("ambiguous dataset lookup")
        matches = [d for d in result["data"] if d["name"] == self.collection]
        if len(matches) > 1:
            raise ValueError("ambiguous dataset name")
        return matches[0]["id"] if matches else None

    def get(self, key):
        dataset = self._dataset()
        if dataset is None:
            return None
        result = self.http.request("GET", "/v1/datasets/" + quote(dataset, safe="") + "/examples")
        data = result["data"]
        if data["dataset_id"] != dataset or result.get("next_cursor"):
            raise ValueError("unexpected dataset readback")
        found = [r for r in data["examples"] if r["id"] == key]
        if not found:
            return None
        if len(found) != 1:
            raise ValueError("duplicate example identity")
        row = found[0]
        payload = row["metadata"].get("spe_observation")
        validate_observation(payload)
        expected = self.store.db.execute(
            "SELECT payload FROM outbox WHERE key=? AND destination='phoenix-dataset'", (key,)
        ).fetchone()
        if expected is None or json.loads(expected[0]) != payload:
            raise ValueError("receiver differs from exact local outbox observation")
        if row["input"] != payload["input"] or row["output"] != payload["observation"]:
            raise ValueError("receiver input/output mismatch")
        if row["metadata"] != {"spe_observation": payload, "is_reference_truth": False}:
            raise ValueError("unexpected receiver metadata")
        prior = self.store.db.execute(
            "SELECT hash FROM phoenix_writes WHERE collection=? AND key=?", (self.collection, key)
        ).fetchone()
        if prior and prior[0] != digest(payload):
            raise ValueError("receiver payload conflicts with durable intent")
        receipt = {
            "dataset_id": dataset,
            "version_id": data["version_id"],
            "example_id": key,
            "example_node_id": row["node_id"],
            "payload_digest": digest(payload),
            "trace_link_verified": False,
        }
        with self.store.db:
            self.store.db.execute(
                "INSERT INTO phoenix_writes VALUES(?,?,?,?,?) ON CONFLICT(collection,key) DO UPDATE SET state=excluded.state,receipt=excluded.receipt",
                (self.collection, key, digest(payload), "readback_verified", canonical(receipt)),
            )
        return payload

    def put(self, key, payload):
        validate_observation(payload)
        if not re.fullmatch(r"[0-9a-f]{64}", key):
            raise ValueError("stable outbox digest key required")
        prior = self.store.db.execute(
            "SELECT hash,state FROM phoenix_writes WHERE collection=? AND key=?", (self.collection, key)
        ).fetchone()
        if prior:
            if prior[0] != digest(payload):
                raise ValueError("write identity conflict")
            # Store.deliver called GET first. Missing after intent could be eventual
            # visibility, timeout or crash: keep pending, never send a second POST.
            raise RuntimeError("existing write intent; read-only reconciliation required")
        dataset = self._dataset()
        with self.store.db:
            self.store.db.execute(
                "INSERT INTO phoenix_writes VALUES(?,?,?,?,NULL)",
                (self.collection, key, digest(payload), "write_started"),
            )
        result = self.http.request(
            "POST",
            "/v1/datasets/upload",
            params={"sync": "true"},
            body={
                "name": self.collection,
                "action": "append" if dataset else "create",
                "description": "SPE redacted generated observations, not reference answers.",
                "inputs": [payload["input"]],
                "outputs": [payload["observation"]],
                "metadata": [{"spe_observation": payload, "is_reference_truth": False}],
                "example_ids": [key],
                # Local spans have not been verified in Phoenix. Do not fabricate a source link.
                "span_ids": [None],
            },
        )
        data = result["data"]
        if not data.get("dataset_id") or not data.get("version_id"):
            raise ValueError("missing receiver receipt")
        with self.store.db:
            self.store.db.execute(
                "UPDATE phoenix_writes SET state='uploaded_unverified',receipt=? WHERE collection=? AND key=?",
                (
                    canonical({"dataset_id": data["dataset_id"], "version_id": data["version_id"]}),
                    self.collection,
                    key,
                ),
            )


def main():
    """Evidence-only sender for the existing host state; no graph or scheduler run."""
    import argparse
    import fcntl
    import time
    from pathlib import Path

    from .store import Store

    parser = argparse.ArgumentParser(description=main.__doc__)
    parser.add_argument("--state-dir", required=True)
    args = parser.parse_args()
    root = Path(args.state_dir)
    if not (root / "runtime.db").is_file():
        parser.error("existing runtime.db required; never infer a state store")
    os.umask(0o077)
    with (root / "writer.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        store = Store(root / "runtime.db")
        try:
            with httpx.Client(trust_env=False, follow_redirects=False) as client:
                sink = PhoenixObservationSink(store, PhoenixHTTP.from_environment(client))
                store.deliver("phoenix-dataset", sink, time.time(), max_rows=2)
            states = dict(
                store.db.execute(
                    "SELECT state,count(*) FROM outbox WHERE destination='phoenix-dataset' GROUP BY state"
                )
            )
            print(canonical({"destination": "phoenix-dataset", "states": states, "business_replayed": False}))
        finally:
            store.close()


if __name__ == "__main__":
    main()
