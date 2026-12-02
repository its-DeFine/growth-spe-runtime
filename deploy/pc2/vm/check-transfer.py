#!/usr/bin/python3
"""Verify byte transport, private mode, and duplicate rejection on the assigned real guest."""
import argparse
import subprocess
import sys
import uuid
from pathlib import Path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("domain")
    args = parser.parse_args()
    transport = [sys.executable, str(Path(__file__).with_name("guest.py")), args.domain]
    target = "/run/spe-transfer-" + uuid.uuid4().hex
    original = b"private-transfer-fixture"
    subprocess.run([*transport, "--put-new", target], input=original, check=True)
    try:
        duplicate = subprocess.run([*transport, "--put-new", target], input=b"duplicate", stderr=subprocess.PIPE)
        if not duplicate.returncode:
            raise RuntimeError("Duplicate upload replaced a destination")
        script = ("from pathlib import Path; import sys; p=Path(sys.argv[1]); "
                  "assert p.read_bytes()==b'private-transfer-fixture' and p.stat().st_mode & 0o777 == 0o600; "
                  "assert not list(p.parent.glob(p.name + '.*.partial'))")
        subprocess.run([*transport, "/usr/bin/python3", "-c", script, target], stdin=subprocess.DEVNULL, check=True)
        print("Guest transfer preserved the original bytes and mode 0600 after a rejected duplicate; no partial files.")
    finally:
        subprocess.run([*transport, "/usr/bin/rm", "--", target], stdin=subprocess.DEVNULL, check=True)


if __name__ == "__main__":
    main()
