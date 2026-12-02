#!/usr/bin/env python3
"""Stand-in for `sops --decrypt --output-type yaml FILE` in unit tests.

Prints FILE unchanged. A file whose first line is FAKE_SOPS_FAIL makes it fail.
"""
import sys

path = sys.argv[-1]
with open(path, "r", encoding="utf-8") as handle:
    data = handle.read()
if data.startswith("FAKE_SOPS_FAIL"):
    print("Failed to get the data key required to decrypt the SOPS file.", file=sys.stderr)
    sys.exit(128)
sys.stdout.write(data)
