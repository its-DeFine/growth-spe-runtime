"""Build the Linux guest image from explicitly selected regular files in one Git commit."""

import argparse
import io
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
LANE = "deploy/pc2/containers"
DOCKERFILE = f"{LANE}/Dockerfile"


def git(*args):
    return subprocess.check_output(["git", "-C", ROOT, *args])


def context(revision, archive):
    commit = git("rev-parse", "--verify", "--end-of-options", f"{revision}^{{commit}}").decode().strip()
    paths = git("show", f"{commit}:{LANE}/runtime-files.txt").decode().splitlines()
    if not paths or paths != sorted(set(paths)) or any(
        not re.fullmatch(r"src/spe_runtime/(?:[a-z0-9_]+/)*[a-z0-9_]+\.(?:py|js|json)", p)
        for p in paths
    ):
        raise ValueError("invalid runtime source allowlist")
    paths.extend([DOCKERFILE, "LICENSE", "NOTICE", "pyproject.toml", "uv.lock"])
    entries = git("ls-tree", "-rz", commit, "--", *paths).split(b"\0")
    if len(entries) - 1 != len(paths):
        raise ValueError("an allowlisted runtime file is missing from the requested commit")
    with tarfile.open(fileobj=archive, mode="w|") as output:
        for entry in filter(None, entries):
            metadata, path = entry.split(b"\t", 1)
            mode, kind, oid = metadata.split()
            if mode not in (b"100644", b"100755") or kind != b"blob" or path.decode() not in paths:
                raise ValueError("runtime image inputs must be named regular files")
            data = git("cat-file", "blob", oid)
            item = tarfile.TarInfo(path.decode())
            item.size = len(data)
            item.mode = 0o644
            output.addfile(item, io.BytesIO(data))
    return commit


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("revision", help="reviewed release commit or ref")
    parser.add_argument("--archive", type=Path, help="write a portable Docker context and skip the local build")
    args = parser.parse_args()
    # Validate the complete archive before submitting any byte to an engine or destination.
    with tempfile.TemporaryFile() as archive:
        commit = context(args.revision, archive)
        archive.seek(0)
        command = ["docker", "build", "--platform", "linux/amd64", "-f", DOCKERFILE, "--build-arg",
                   f"SPE_REVISION={commit}", "-t", f"spe-runtime:{commit}", "-"]
        if args.archive is None:
            subprocess.run(command, stdin=archive, check=True)
        else:
            with args.archive.open("xb") as destination:
                shutil.copyfileobj(archive, destination)
            print(" ".join(command[:-1]), f"- < {args.archive.name}", file=sys.stderr)


if __name__ == "__main__":
    main()
