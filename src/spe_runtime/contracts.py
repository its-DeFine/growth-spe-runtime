from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from hashlib import sha256
from urllib.parse import urlsplit, urlunsplit

from . import __version__

VERSION = f"spe-runtime/{__version__}"  # one version source (S9)


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def digest(value):
    return sha256(canonical(value).encode()).hexdigest()


def instant(value):
    stamp = datetime.fromisoformat(value)
    if stamp.tzinfo is None:
        raise ValueError("timezone required")
    return stamp.astimezone(UTC)


def amount(value):
    result = Decimal(str(value))
    if not result.is_finite() or result < 0:
        raise ValueError("finite nonnegative amount required")
    return result


def redact(text):
    # Defence in depth only; not certification of publication rights or de-identification.
    text = re.sub(r"(?i)\b(?:bearer\s+|(?:api[_-]?key|token|password)\s*[:=]\s*)\S+", "[REDACTED]", text)
    text = re.sub(r"[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}", "[EMAIL]", text)
    text = re.sub(r"<@!?\d+>", "[USER]", text)
    return text


def safe_url(value):
    url = urlsplit(value)
    if url.scheme != "https" or not url.hostname or url.username or url.password:
        raise ValueError("HTTPS citation without credentials required")
    # No signed query parameters or fragments in retained citations.
    return urlunsplit((url.scheme, url.netloc, url.path, "", ""))


@dataclass(frozen=True)
class SourcePolicy:
    source_id: str
    revision: str
    access_basis: str
    ingest_allowed: bool = False
    publish_allowed: bool = False
    model_processing_allowed: bool = False
    training_allowed: bool = False
    expires_at: str = "1970-01-01T00:00:00Z"

    def check(self, now, purpose="ingest"):
        if not self.access_basis or not self.revision or instant(now) >= instant(self.expires_at):
            raise PermissionError("source permission absent or expired")
        if not {
            "ingest": self.ingest_allowed,
            "publish": self.publish_allowed,
            "model": self.model_processing_allowed,
            "training": self.training_allowed,
        }[purpose]:
            raise PermissionError(f"source not permitted for {purpose}")
