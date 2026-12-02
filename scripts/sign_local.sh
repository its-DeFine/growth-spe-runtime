#!/bin/sh
# Sign stdin with the local owner key created by scripts/setup_local_trust.py (raw Ed25519 signature on stdout).
set -eu
KEY="${SPE_LOCAL_KEY:-$HOME/.spe-local/owner-local-1.pem}"
OPENSSL="$(command -v /opt/homebrew/opt/openssl@3/bin/openssl || command -v openssl)"
exec "$OPENSSL" pkeyutl -sign -rawin -inkey "$KEY" -in /dev/stdin
