"""Pure adapters. No credentials, HTTP client, user-account automation or scraping."""

import json
import math
from typing import Protocol

from .contracts import SourcePolicy, instant, redact, safe_url


class SourceAdapter(Protocol):
    def normalize(self, records: list[dict], policy: SourcePolicy, now: str) -> list[dict]: ...


class PermittedExport:
    """Normalized JSON export contract; exporter permission is a separate prerequisite."""

    def normalize(self, records, policy, now):
        policy.check(now)
        result = []
        if len(records) > 1000:
            raise ValueError("bounded batch required")
        for row in records:
            if not isinstance(row.get("text", ""), str) or type(row.get("deleted", False)) is not bool:
                raise ValueError("text and deleted must have exact types")
            if row["source_id"] != policy.source_id:
                raise PermissionError("source mismatch")
            if len(row.get("text", "").encode()) > 32768:
                raise ValueError("record too large")
            observed = instant(row["observed_at"])
            if observed > instant(now):
                raise ValueError("future observation")
            if type(row["cursor"]) is not int or row["cursor"] < 0:
                raise ValueError("nonnegative monotonic export cursor required")
            if not isinstance(row["record_id"], str) or not row["record_id"]:
                raise ValueError("stable record identity required")
            result.append(
                {
                    "source_id": policy.source_id,
                    "record_id": row["record_id"],
                    "cursor": row["cursor"],
                    "observed_at": row["observed_at"],
                    "url": safe_url(row["url"]),
                    "text": redact(row.get("text", "")),
                    "deleted": bool(row.get("deleted", False)),
                    "policy_revision": policy.revision,
                }
            )
        return result


def discord_request(channel_id, *, before=None, after=None, limit=100):
    """Official REST request plan only. Bot auth supplied later by an approved host transport."""
    if not str(channel_id).isdigit() or not 1 <= limit <= 100 or (before and after):
        raise ValueError("invalid Discord page")
    query = {"limit": limit}
    for key, value in (("before", before), ("after", after)):
        if value is not None:
            if not str(value).isdigit():
                raise ValueError("snowflake required")
            query[key] = str(value)
    return {
        "method": "GET",
        "path": f"/channels/{channel_id}/messages",
        "query": query,
        "auth_kind": "bot",
        "requires": ["VIEW_CHANNEL", "READ_MESSAGE_HISTORY", "MESSAGE_CONTENT"],
    }


def retry_delay(status, headers, body):
    """Return delay to host scheduler; never sleeps or retries a forbidden source."""
    if status in (401, 403):
        raise PermissionError("stop and reconcile source access")
    if status == 429:
        delay = float(headers.get("Retry-After", body.get("retry_after", 1)))
    elif status >= 500:
        delay = 30.0
    else:
        delay = (
            float(headers.get("X-RateLimit-Reset-After", 0))
            if headers.get("X-RateLimit-Remaining") == "0"
            else 0
        )
    if delay < 0 or not math.isfinite(delay):
        raise ValueError("invalid rate-limit delay")
    return delay


def load_export(path, policy, now):
    """Versioned bounded normalized export; grant stays OUTSIDE untrusted envelope.

    Export producer owns per-record monotonic version cursors (not message IDs).
    Explicit tombstones require a higher cursor. Omitted records are not deletions.
    """
    with open(path, "rb") as stream:
        raw = stream.read(2_000_001)
    if len(raw) > 2_000_000:
        raise ValueError("export exceeds byte budget")
    value = json.loads(raw)
    if not isinstance(value, dict) or set(value) != {"schema_version", "records"}:
        raise ValueError("normalized export envelope required; no embedded grants")
    if type(value["schema_version"]) is not int or value["schema_version"] != 1:
        raise ValueError("unsupported export schema")
    if not isinstance(value["records"], list):
        raise TypeError("records must be a list")
    return PermittedExport().normalize(value["records"], policy, now)
