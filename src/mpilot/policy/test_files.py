"""Test-file classifier (SPEC §11.2, D2): the interface and the D2 implementation (P2-15).

The three predicates are independent, not exclusive classes: `tests/conftest.py` is both a
test file and a test config, and `package.json` embeds test config (`scripts.test`, `jest`)
without being one. Each predicate feeds different gate checks:
- `is_test_file` -> (c) deletions, (d) hunks only inside `test_touch` steps, baseline hashes
- `is_test_config` -> (e) the whole file is gated
- `may_embed_test_config` -> (e) only the test-config sections of the file are gated
"""

from __future__ import annotations

import re
from collections.abc import Collection
from dataclasses import dataclass, field
from fnmatch import translate
from typing import Final, Protocol, runtime_checkable

from mpilot.models.artifacts import TreeSnapshot, check_rel_path


@runtime_checkable
class TestFileClassifier(Protocol):
    """Classifies workspace-relative POSIX paths. Pure: no file I/O.

    An implementation is built per run from host-owned data only: the D2 patterns, the
    jest/vitest `setupFiles` targets read from the base tree, and the files named in the
    baseline JUnit results. Never from anything the sandbox reports later.

    (No `__test__ = False` here: on a Protocol it would become a required member. Tests
    import this module rather than the name, so pytest never tries to collect it.)
    """

    def is_test_file(self, rel_path: str) -> bool:
        """D2 test-file patterns (`tests/**`, `test/**`, `testdata/**`, `test_*.py`,
        `*_test.py`, `*.test.*`, `*.spec.*`, `__tests__/**`, `src/test/**`), snapshots
        (`__snapshots__/**`, `*.snap`), jest/vitest setup files, and files the baseline
        JUnit results name."""
        ...

    def is_test_config(self, rel_path: str) -> bool:
        """Whole-file test configs (D2): `conftest.py`, jest/vitest configs including
        `vitest.workspace`, `pytest.ini`, `.mocharc*`, `.coveragerc`, nyc/c8 configs."""
        ...

    def may_embed_test_config(self, rel_path: str) -> bool:
        """Files with test-config sections (D2): `package.json` (`scripts.test`, `jest`,
        `mocha`, `nyc`, `c8`), `vite.config.*` (its `test` section),
        `pyproject.toml` (`[tool.pytest]`, coverage), `setup.cfg` (`[tool:pytest]`),
        `tox.ini` (`[pytest]`), and the Surefire / Gradle build files (excludes, filters).
        Any file may also carry `--cov-fail-under`; that is checked on content, in (e)."""
        ...


# ---------------------------------------------------------------- the D2 implementation (P2-15)
#
# Every pattern matches at any depth (a monorepo package or a Python package has its own
# `tests/`, and Maven modules each have `src/test/`) and ignores case. Both readings classify
# more files, never fewer: a test file missed here could be deleted or edited with no gate
# noticing, while a production file classified as a test can only make a migration stop and
# ask (its edits must then sit in a `test_touch` step).

#: A path with one of these directories above it is a test file, compared lower-cased:
#: D2's `tests/**`, `test/**`, `testdata/**`, `__tests__/**`, `__snapshots__/**`
#: (`src/test/**` is inside `test/**`), plus jest's manual mocks `__mocks__/**` and the
#: `spec/**` directory mocha and rspec-style suites use.
TEST_DIRS: Final = frozenset(
    {"tests", "test", "testdata", "__tests__", "__snapshots__", "__mocks__", "spec"}
)
#: A file whose name matches one of these is a test file. The last three are setup files
#: that need no config to be loaded or are named by convention (create-react-app loads
#: `src/setupTests.*` on its own), so they count even when a config cannot be read.
TEST_NAMES: Final = (
    "test_*.py",
    "*_test.py",
    "*.test.*",
    "*.spec.*",
    "*.snap",
    "setupTests.*",
    "jest.setup.*",
    "vitest.setup.*",
)
#: Whole-file test configs, by file name at any depth.
CONFIG_NAMES: Final = (
    "conftest.py",
    "jest.config.*",
    "jest.*.config.*",
    "jest.preset.*",
    "jest-preset.*",
    "vitest.config.*",
    "vitest.*.config.*",
    "vitest.workspace.*",
    "pytest.ini",
    ".pytest.ini",
    "pytest.toml",
    ".pytest.toml",
    ".mocharc",
    ".mocharc.*",
    ".coveragerc",
    ".nycrc",
    ".nycrc.*",
    "nyc.config.*",
    ".c8rc",
    ".c8rc.*",
)
#: Files whose test-config sections (e) gates, by file name at any depth: package.json
#: (`scripts.test`, and the `jest`, `mocha`, `nyc` and `c8` keys), pyproject.toml
#: (`[tool.pytest*]`, `[tool.coverage*]`), setup.cfg (`[tool:pytest]`, `[coverage:*]`), tox.ini
#: (`[pytest]`), vite configs (vitest reads their `test` section when there is no vitest
#: config), and the Surefire / Gradle build files (any `*.gradle` script can apply test filters).
EMBEDDING_NAMES: Final = (
    "package.json",
    "pyproject.toml",
    "setup.cfg",
    "tox.ini",
    "vite.config.*",
    "vite.*.config.*",
    "pom.xml",
    "*.gradle",
    "*.gradle.kts",
)


def _one_regex(patterns: tuple[str, ...]) -> re.Pattern[str]:
    """The patterns as one regex, `fnmatch` semantics ignoring case: one match per name
    instead of one per pattern (a tree has up to 200,000 paths)."""
    return re.compile("|".join(translate(p) for p in patterns), re.IGNORECASE)


_TEST_NAME = _one_regex(TEST_NAMES)
_CONFIG_NAME = _one_regex(CONFIG_NAMES)
_EMBEDDING_NAME = _one_regex(EMBEDDING_NAMES)


def _checked(paths: Collection[str]) -> frozenset[str]:
    return frozenset(check_rel_path(p) for p in paths)


@dataclass(frozen=True)
class D2Classifier:
    """The D2 classifier. `setup_files` are the targets of jest/vitest options that load test
    code, `named_files` the files the baseline results name, and `config_files` the modules
    jest/vitest configs load (a `preset`, a relative `require`/`import`), all read from
    host-owned data (`policy/test_scan.py`); everything else is the fixed patterns above.
    Pure: no I/O.

    Every predicate refuses (ValueError) a path that is not workspace-relative: callers pass
    tree and diff paths, which are validated already, so anything else is a bug upstream."""

    setup_files: frozenset[str] = field(default_factory=frozenset)
    named_files: frozenset[str] = field(default_factory=frozenset)
    config_files: frozenset[str] = field(default_factory=frozenset)

    def __post_init__(self) -> None:
        object.__setattr__(self, "setup_files", _checked(self.setup_files))
        object.__setattr__(self, "named_files", _checked(self.named_files))
        object.__setattr__(self, "config_files", _checked(self.config_files))

    def is_test_file(self, rel_path: str) -> bool:
        parts = check_rel_path(rel_path).split("/")
        return (
            any(d.lower() in TEST_DIRS for d in parts[:-1])
            or _TEST_NAME.match(parts[-1]) is not None
            or rel_path in self.setup_files
            or rel_path in self.named_files
        )

    def is_test_config(self, rel_path: str) -> bool:
        name = check_rel_path(rel_path).rsplit("/", 1)[-1]
        return _CONFIG_NAME.match(name) is not None or rel_path in self.config_files

    def may_embed_test_config(self, rel_path: str) -> bool:
        return _EMBEDDING_NAME.match(check_rel_path(rel_path).rsplit("/", 1)[-1]) is not None


def hash_test_files(snapshot: TreeSnapshot, classifier: TestFileClassifier) -> dict[str, str]:
    """§11.2 "every test file with its SHA-256 hash": path -> sha256 for every test file in
    `snapshot`, sorted by path. Pass the host walk of the workspace (`Workspace.walk_tree`,
    §9.5); its hashes are of the bytes (a symlink's of its target string, never followed).
    Test configs are not included: (e) judges them from the diff, whole or by section."""
    return {
        path: entry.sha256
        for path, entry in sorted(snapshot.entries.items())
        if classifier.is_test_file(path)
    }
