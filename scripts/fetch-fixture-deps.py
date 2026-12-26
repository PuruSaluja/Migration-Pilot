#!/usr/bin/env python3
"""Download the offline fixtures' dependencies (P2-16). Needs the network, once.

    python3 scripts/fetch-fixture-deps.py                      # fill tests/fixtures/repos/.deps/
    python3 scripts/fetch-fixture-deps.py --vendor-lock PATH   # after regenerating a lockfile

Nothing is trusted: an npm tarball must match the `integrity` in the fixture's committed
`package-lock.json`, a wheel the `--hash` in its `requirements.txt`, and a file that does not
is never written. Standard library only; no personal data is sent.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import re
import urllib.request
from collections.abc import Callable
from pathlib import Path

REPOS = Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "repos"
NPM = "https://registry.npmjs.org"
PYPI = "https://pypi.org/pypi"
USER_AGENT = "fetch-fixture-deps"
_PIN = re.compile(r"^([A-Za-z0-9._-]+)==(\S+) --hash=sha256:([0-9a-f]{64})$")

Get = Callable[[str], bytes]


def download(url: str) -> bytes:
    if not url.startswith("https://"):
        raise SystemExit(f"refusing a non-https url: {url}")
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=60) as response:
        data: bytes = response.read()
    return data


def _name(key: str) -> str:
    """The package a `packages` key installs: `node_modules/a/node_modules/@s/b` is `@s/b`."""
    return key.split("node_modules/")[-1]


def _tarball(name: str, version: str) -> str:
    return f"{name.lstrip('@').replace('/', '__')}-{version}.tgz"


def _url(name: str, version: str) -> str:
    return f"{NPM}/{name}/-/{name.split('/')[-1]}-{version}.tgz"


def _write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    part = path.with_name(path.name + ".part")
    part.write_bytes(data)
    part.replace(path)


def vendor_lock(lockfile: Path) -> None:
    """Point every entry of a registry `package-lock.json` at `file:vendor/<tarball>`."""
    lock = json.loads(lockfile.read_text())
    for key, entry in lock["packages"].items():
        if not key:
            continue
        name = entry.get("name", _name(key))
        if entry["resolved"] == _url(name, entry["version"]):
            entry["resolved"] = f"file:vendor/{_tarball(name, entry['version'])}"
        elif not entry["resolved"].startswith("file:vendor/"):
            raise SystemExit(f"{key}: not a registry tarball: {entry['resolved']}")
    lockfile.write_text(json.dumps(lock, indent=2) + "\n")


def fetch_npm(lockfile: Path, out: Path, get: Get = download) -> None:
    for key, entry in json.loads(lockfile.read_text())["packages"].items():
        if not key:
            continue
        name = entry.get("name", _name(key))
        dest = out / _tarball(name, entry["version"])
        algorithm, _, expected = entry["integrity"].partition("-")
        if algorithm != "sha512":
            raise SystemExit(f"{key}: integrity is not sha512")
        data = dest.read_bytes() if dest.is_file() else get(_url(name, entry["version"]))
        if base64.b64encode(hashlib.sha512(data).digest()).decode() != expected:
            raise SystemExit(f"{dest.name}: does not match its integrity in {lockfile}")
        if not dest.is_file():
            _write(dest, data)


def fetch_wheels(requirements: Path, out: Path, get: Get = download) -> None:
    out.mkdir(parents=True, exist_ok=True)
    have = {hashlib.sha256(p.read_bytes()).hexdigest() for p in out.glob("*.whl")}
    for line in requirements.read_text().splitlines():
        if not line or line.startswith("-"):
            continue
        pin = _PIN.match(line)
        if pin is None:
            raise SystemExit(f"{requirements}: not `name==version --hash=sha256:...`: {line}")
        name, version, digest = pin.groups()
        if digest in have:
            continue
        files = json.loads(get(f"{PYPI}/{name}/{version}/json"))["urls"]
        wanted = [f for f in files if f["digests"]["sha256"] == digest]
        if not wanted or Path(wanted[0]["filename"]).name != wanted[0]["filename"]:
            raise SystemExit(f"{name}=={version}: PyPI has no file with sha256 {digest}")
        data = get(wanted[0]["url"])
        if hashlib.sha256(data).hexdigest() != digest:
            raise SystemExit(f"{name}=={version}: download does not match its sha256")
        _write(out / wanted[0]["filename"], data)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--vendor-lock", type=Path, help="rewrite a package-lock.json")
    args = parser.parse_args()
    if args.vendor_lock is not None:
        vendor_lock(args.vendor_lock)
        return
    deps = REPOS / ".deps"
    for lockfile in sorted(REPOS.glob("*/package-lock.json")):
        fetch_npm(lockfile, deps / "npm")
    for requirements in sorted(REPOS.glob("*/requirements.txt")):
        fetch_wheels(requirements, deps / "wheels")
    print("fixture dependencies are in tests/fixtures/repos/.deps")


if __name__ == "__main__":
    main()
