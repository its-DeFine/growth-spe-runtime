"""Versioned discovery + incentive design graph. Private proposals are not accepted inputs.

Since the S9 cut-over the graph, its nodes and the combined rules are ``v2.built`` only.
"""

from .graphs import Runtime
from .v2.built import unit_name

COMBINED_VERSION = unit_name("discovery-incentives")  # derives from spe_runtime.__version__


class CombinedRuntime(Runtime):
    def build_combined(self):
        return self.build("discovery-incentives")
