"""The runnable offline fixtures (P2-16, FR-4): their labels, and `materialize`.

The sources live in `tests/fixtures/repos/<name>/`. Their dependencies are not committed:
`scripts/fetch-fixture-deps.py` downloads them once into `tests/fixtures/repos/.deps/`,
checked against the hashes in the fixtures' lockfiles, and `materialize` copies what a
fixture needs into its `vendor/` directory. Installing it then needs no registry.
"""

from __future__ import annotations

import json
import shutil
from dataclasses import dataclass
from pathlib import Path

from mpilot.models.domain import Ecosystem

REPOS = Path(__file__).resolve().parents[1] / "fixtures" / "repos"
DEPS = REPOS / ".deps"
FETCH_HINT = "run `python3 scripts/fetch-fixture-deps.py` once (it needs the network)"


@dataclass(frozen=True)
class Fixture:
    name: str
    ecosystem: Ecosystem
    #: Tests in one run.
    tests: int
    #: IDs that fail in every run.
    failing: frozenset[str] = frozenset()
    #: IDs that fail in the second of three runs and pass in the others.
    flaky: frozenset[str] = frozenset()


FIXTURES: dict[str, Fixture] = {
    f.name: f
    for f in (
        Fixture("py-green", Ecosystem.PYTHON, tests=6),
        Fixture(
            "py-flaky",
            Ecosystem.PYTHON,
            tests=24,
            flaky=frozenset({"tests.test_flaky::test_fails_on_the_second_run_only"}),
        ),
        Fixture(
            "py-red",
            Ecosystem.PYTHON,
            tests=6,
            failing=frozenset({"tests.test_cart::test_total_of_several_lines"}),
        ),
        Fixture("node-green", Ecosystem.NODE, tests=5),
        Fixture(
            "node-red",
            Ecosystem.NODE,
            tests=5,
            failing=frozenset({"test/cart.test.js › total › adds several lines"}),
        ),
    )
}


def _need(path: Path) -> Path:
    if not path.is_file():
        raise RuntimeError(f"fixture dependency {path.name} is missing: {FETCH_HINT}")
    return path


def vendored(lockfile: Path) -> list[str]:
    """The tarball names a fixture's `package-lock.json` installs from `vendor/`."""
    names = []
    for key, entry in json.loads(lockfile.read_text())["packages"].items():
        if key:
            resolved = entry["resolved"]
            if not resolved.startswith("file:vendor/"):
                raise ValueError(f"{lockfile}: {key} is not vendored: {resolved}")
            names.append(resolved.removeprefix("file:vendor/"))
    return sorted(set(names))


def materialize(name: str, dest: Path) -> Path:
    """Copy fixture `name` to `dest` (which must not exist) with its `vendor/` filled."""
    fixture = FIXTURES[name]
    shutil.copytree(REPOS / name, dest)
    vendor = dest / "vendor"
    vendor.mkdir()
    if fixture.ecosystem is Ecosystem.NODE:
        for tarball in vendored(dest / "package-lock.json"):
            shutil.copyfile(_need(DEPS / "npm" / tarball), vendor / tarball)
    else:
        wheels = sorted((DEPS / "wheels").glob("*.whl"))
        if not wheels:
            raise RuntimeError(f"no fixture wheels: {FETCH_HINT}")
        for wheel in wheels:
            shutil.copyfile(wheel, vendor / wheel.name)
    return dest
