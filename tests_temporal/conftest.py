"""Boot the standalone suite; only the real-server lab cases need shared assets."""

import os
import shutil
import sys
from pathlib import Path

CLONE = Path(__file__).resolve().parents[1]
SHARED = Path(os.environ.get("SPE_AB_SHARED", CLONE.parent / "shared")).resolve()
lab_cli = SHARED / "bin" / "temporal"
TEMPORAL = Path(os.environ.get("SPE_AB_TEMPORAL") or
                (lab_cli if lab_cli.is_file() else shutil.which("temporal") or lab_cli)).resolve()

for path in (CLONE / "src", CLONE, CLONE / "tests_temporal/replay_support", SHARED):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

LAB = SHARED.joinpath("fixture_port.py").is_file() and TEMPORAL.is_file()
