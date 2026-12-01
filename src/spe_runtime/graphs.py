"""The built graphs (S9 cut-over); host owns scheduling, identity and final effects.

``Runtime.build`` returns the ``v2.built.BuiltGraphs`` graphs: failures and rejections are
route values on conditional edges, run identity is the Temporal workflow input
(``v2.contracts.Context``), and input budgets are checked by ``admit`` before a run starts.
The node bodies live only in ``v2/built.py``.

This class adds the preflight API that callers use outside a run. These methods raise,
because they are boundary checks with no graph to route in.
"""

from .analysis import report
from .contracts import digest, instant
from .v2.built import FRESH_SECONDS, BuiltGraphs, admit, local_context

__all__ = ["Runtime", "admit", "local_context"]


class Runtime(BuiltGraphs):
    def check_sources(self, records, purpose="ingest"):
        found = self.source_failure(records, purpose)
        if found:
            raise PermissionError(found[1])

    def require_reviewed(self, artifact):
        found = self.upstream_failure(artifact)
        if found:
            raise PermissionError(found[1])

    def publication_ready(self, artifact):
        """Preflight only; no publisher exists in this slice."""
        self.require_reviewed(artifact)
        if artifact["kind"] != "report":
            raise ValueError("report required")
        self.check_sources(artifact["items"], "publish")
        if any(
            (instant(self.clock()) - instant(item["observed_at"])).total_seconds() > FRESH_SECONDS
            for item in artifact["items"]
        ):
            raise ValueError("stale sources require a corrected report")
        current = report(self.store.records(), artifact["as_of"])
        if digest(current) != digest(artifact):
            raise PermissionError("superseded source content")
        return {"content_digest": digest(artifact), "effect": "none", "publication_authorized": False}
