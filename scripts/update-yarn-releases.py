#!/usr/bin/env python3
"""Writes src/mpilot/verify/yarn_releases.json: every yarn from 2 on that npm has, with the
SHA-512 of its package (P2-22j). Run it when a new yarn is out, and read the diff: a hash that
is already there must never change, which this refuses."""

from __future__ import annotations

import json
import sys
import urllib.request
from pathlib import Path

URL = "https://registry.npmjs.org/@yarnpkg/cli-dist"
TABLE = Path(__file__).parent.parent / "src" / "mpilot" / "verify" / "yarn_releases.json"


def main() -> int:
    with urllib.request.urlopen(URL, timeout=60) as answer:
        versions = json.load(answer)["versions"]
    found = {v: about["dist"]["integrity"] for v, about in versions.items() if "-git." not in v}
    old = json.loads(TABLE.read_text(encoding="utf-8")) if TABLE.exists() else {}
    changed = [v for v, pin in old.items() if found.get(v, pin) != pin]
    if changed:
        sys.stderr.write(f"npm now gives another hash for: {', '.join(changed)}\n")
        return 1
    TABLE.write_text(json.dumps({**found, **old}, indent=1, sort_keys=True) + "\n", "utf-8")
    sys.stdout.write(f"{len(found.keys() - old.keys())} new, {len({**found, **old})} in all\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
