"""Build a wheel from a Git commit, with the supported runtime capabilities in the wheel."""

import argparse
import json
import subprocess
import tarfile
from pathlib import Path
from tempfile import TemporaryDirectory


def build(ref: str, out_dir: Path) -> None:
    checkout = Path(__file__).resolve().parents[1]
    commit = subprocess.check_output(
        ["git", "rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}"], cwd=checkout, text=True
    ).strip()
    with TemporaryDirectory() as temporary:
        root = Path(temporary)
        archive = root / "source.tar"
        subprocess.run(["git", "archive", "--output", archive, commit], cwd=checkout, check=True)
        source = root / "source"
        with tarfile.open(archive) as contents:
            contents.extractall(source, filter="data")
        package = source / "src" / "spe_runtime"
        metadata = {"commit": commit, "w1_w2_gap_loop": (package / "v2" / "gap_loop.py").is_file()}
        (package / "build_provenance.json").write_text(json.dumps(metadata, sort_keys=True) + "\n")
        subprocess.run(
            ["uv", "build", "--offline", "--no-sources", "--wheel", "--out-dir", out_dir, source],
            check=True,
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("ref", help="commit or Git ref to build (uncommitted changes are excluded)")
    parser.add_argument("--out-dir", type=Path, required=True)
    args = parser.parse_args()
    build(args.ref, args.out_dir.resolve())
