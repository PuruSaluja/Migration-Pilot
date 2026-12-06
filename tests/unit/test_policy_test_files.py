"""P2-15 (SPEC §11.2, FR-14, D2): the test-file classifier and test-file hashing.

Tests first, one group per D2 rule. The patterns match at any depth (a monorepo package or a
Python package has its own `tests/`) and ignore case (both readings classify more, never
fewer: the spec-reviewer's B3), and the three predicates are independent. Hashes come from
the host walk (`Workspace.walk_tree`), never from sandbox git.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from mpilot.models.artifacts import ArtifactRules, TreeEntry, TreeSnapshot
from mpilot.policy import test_files as tf
from mpilot.policy.test_files import D2Classifier, hash_test_files
from mpilot.sandbox.workspace import HostWorkspace

C = D2Classifier()


# ---------------------------------------------------------------- test-file patterns (D2)

TEST_FILES = [
    # tests/**, test/**, testdata/**, __tests__/**, src/test/**: the directory at any depth
    "tests/test_a.py",
    "tests/helpers/factory.py",  # anything under the directory, not only test modules
    "tests/data/input.json",
    "pkg/tests/test_a.py",  # a Python package's own tests
    "packages/web/tests/util.ts",  # a monorepo package's tests
    "test/math.spec.js",
    "lib/test/helpers.js",
    "testdata/golden.txt",
    "internal/parser/testdata/case1.in",
    "__tests__/a.js",
    "src/components/__tests__/Button.jsx",
    "src/test/java/com/acme/FooTest.java",
    "module-a/src/test/resources/app.properties",
    # test_*.py, *_test.py
    "test_a.py",
    "src/pkg/test_util.py",
    "test_.py",
    "a_test.py",
    "pkg/_test.py",
    # *.test.*, *.spec.*
    "src/a.test.js",
    "src/a.test.tsx",
    "a.b.test.ts",
    "src/a.spec.ts",
    "e2e/login.spec.mjs",
    ".test.js",
    # snapshots: __snapshots__/**, *.snap
    "src/__snapshots__/Button.test.jsx.snap",
    "__snapshots__/anything.txt",
    "a.snap",
    "deep/er/x.snap",
    # case does not matter (a `Tests/` folder a runner is pointed at is still tests)
    "Tests/x.py",
    "TEST/x.py",
    "src/Test/x.java",
    "Test_a.py",
    "a_Test.py",
    "a.Test.js",
    "a.SPEC.ts",
    "a.SNAP",
    # beyond D2's list: jest manual mocks, and the spec/ directory mocha and rspec suites use
    "__mocks__/axios.js",
    "src/__mocks__/fs.ts",
    "spec/widget.js",
    "SPEC/helpers.rb",
]

NOT_TEST_FILES = [
    "src/app.py",
    "README.md",
    "tests",  # a file named like the directory is not under it
    "test",
    "testing/helpers.py",
    "my_tests/x.py",
    "testsuite/x.py",
    "contest/x.py",
    "latest/x.py",
    "test-utils/render.js",
    "test.py",  # neither test_*.py nor *_test.py
    "attest.py",
    "contest.py",
    "test_a.pyc",
    "test_a.py.bak",
    "a_test.pyx",
    "a.spec",  # *.spec.* needs something after .spec
    "a.test",
    "a.testing.js",
    "snapshots/a.txt",
    "a.snapshot",
    "src/protest/x.js",
    "specs/x.js",
    "mocks/x.js",
    "inspect/x.js",
    "conftest.py",  # a test config (below), not a test file by pattern
    "package.json",
]


@pytest.mark.parametrize("path", TEST_FILES)
def test_every_d2_pattern_classifies_a_test_file(path: str) -> None:
    assert C.is_test_file(path)


@pytest.mark.parametrize("path", NOT_TEST_FILES)
def test_near_misses_are_not_test_files(path: str) -> None:
    assert not C.is_test_file(path)


# ---------------------------------------------------------------- setup files and named files


@pytest.mark.parametrize(
    "path",
    [
        "src/setupTests.js",  # create-react-app loads it without any config
        "src/setupTests.ts",
        "jest.setup.js",
        "packages/a/jest.setup.ts",
        "vitest.setup.ts",
        "web/vitest.setup.mts",
    ],
)
def test_conventional_setup_files_are_test_files_without_config(path: str) -> None:
    assert C.is_test_file(path)


@pytest.mark.parametrize("path", ["setupTests", "src/setup.js", "jest.setup", "vitest.setupx.ts"])
def test_other_setup_like_names_need_a_config_to_point_at_them(path: str) -> None:
    assert not C.is_test_file(path)


def test_setup_files_and_files_named_in_results_are_test_files() -> None:
    c = D2Classifier(
        setup_files=frozenset({"config/polyfills.js"}),
        named_files=frozenset({"e2e/widget.js", "checks/check_api.py"}),
    )
    assert c.is_test_file("config/polyfills.js")
    assert c.is_test_file("e2e/widget.js")
    assert c.is_test_file("checks/check_api.py")
    assert not c.is_test_file("config/other.js")
    assert not c.is_test_file("e2e/other.js")


def test_config_modules_a_jest_config_loads_are_test_configs() -> None:
    c = D2Classifier(config_files=frozenset({"config/jest.base.js"}))
    assert c.is_test_config("config/jest.base.js")
    assert not c.is_test_file("config/jest.base.js")
    assert not c.is_test_config("config/other.js")


def test_named_and_setup_files_must_be_valid_paths() -> None:
    with pytest.raises(ValueError, match="relative"):
        D2Classifier(named_files=frozenset({"/etc/passwd"}))
    with pytest.raises(ValueError, match=r"'\.\.'"):
        D2Classifier(setup_files=frozenset({"a/../b.js"}))


# ---------------------------------------------------------------- test configs (whole file)

TEST_CONFIGS = [
    "conftest.py",
    "tests/conftest.py",
    "src/pkg/conftest.py",
    "jest.config.js",
    "jest.config.ts",
    "jest.config.mjs",
    "jest.config.cjs",
    "jest.config.json",
    "packages/a/jest.config.js",
    "jest.e2e.config.js",  # a second config a script passes with --config
    "jest.preset.js",  # Nx: the shared jest config
    "jest-preset.js",  # jest's own preset file name
    "presets/jest-preset.json",
    "vitest.config.ts",
    "vitest.config.mts",
    "vitest.e2e.config.ts",
    "vitest.workspace.ts",
    "vitest.workspace.json",
    "packages/a/vitest.config.js",
    "pytest.ini",
    ".pytest.ini",
    "pytest.toml",  # pytest 9
    ".pytest.toml",
    ".mocharc",
    ".mocharc.js",
    ".mocharc.cjs",
    ".mocharc.json",
    ".mocharc.jsonc",
    ".mocharc.yaml",
    ".mocharc.yml",
    ".coveragerc",
    ".nycrc",
    ".nycrc.json",
    ".nycrc.yaml",
    ".nycrc.yml",
    "nyc.config.js",
    "nyc.config.cjs",
    ".c8rc",
    ".c8rc.json",
    "Conftest.py",  # case does not matter
    "Jest.config.js",
    "PYTEST.INI",
]

NOT_TEST_CONFIGS = [
    "package.json",  # embeds test config; checked by section, not whole
    "pyproject.toml",
    "setup.cfg",
    "tox.ini",
    "vite.config.ts",
    "jest.js",
    "jestconfig.js",
    "my.jest.config.js",
    "vitest.ts",
    "conftest.pyc",
    "conftest_old.py",
    "pytest.ini.bak",
    "mocharc.js",
    "coveragerc",
    "src/app.py",
]


@pytest.mark.parametrize("path", TEST_CONFIGS)
def test_whole_file_test_configs(path: str) -> None:
    assert C.is_test_config(path)


@pytest.mark.parametrize("path", NOT_TEST_CONFIGS)
def test_not_whole_file_test_configs(path: str) -> None:
    assert not C.is_test_config(path)


EMBEDDING = [
    "package.json",  # scripts.test, the jest key
    "packages/a/package.json",
    "pyproject.toml",  # [tool.pytest.ini_options], [tool.coverage]
    "setup.cfg",  # [tool:pytest], [coverage:*]
    "tox.ini",  # [pytest]
    "vite.config.ts",  # vitest reads its `test` section when there is no vitest config
    "vite.config.mjs",
    "web/vite.config.js",
    "pom.xml",  # Surefire excludes
    "module/pom.xml",
    "build.gradle",  # Gradle test filters
    "build.gradle.kts",
    "gradle/test.gradle",  # an applied script can filter tests too
    "buildSrc/src/main/kotlin/conventions.gradle.kts",
    "vite.e2e.config.ts",
    "Package.json",  # case does not matter
    "POM.xml",
]


@pytest.mark.parametrize("path", EMBEDDING)
def test_files_that_may_embed_test_config(path: str) -> None:
    assert C.may_embed_test_config(path)


@pytest.mark.parametrize(
    "path",
    [
        "package-lock.json",
        "pyproject.toml.bak",
        "setup.py",
        "vite.config",
        "jest.config.js",
        "README.md",
        "gradle.properties",
        "settings.gradle.bak",
    ],
)
def test_files_that_do_not_embed_test_config(path: str) -> None:
    assert not C.may_embed_test_config(path)


def test_the_three_predicates_are_independent() -> None:
    assert C.is_test_file("tests/conftest.py")
    assert C.is_test_config("tests/conftest.py")
    assert not C.is_test_file("conftest.py")
    assert C.is_test_config("conftest.py")
    assert C.may_embed_test_config("package.json")
    assert not C.is_test_file("package.json")
    assert not C.is_test_config("package.json")
    assert C.is_test_file("tests/jest.config.js")
    assert C.is_test_config("tests/jest.config.js")


@pytest.mark.parametrize(
    "path", ["", "/abs/tests/a.py", "a/../tests/x.py", "./tests/a.py", "a//b", ".git/x", "a\\b"]
)
def test_a_path_that_is_not_workspace_relative_is_refused(path: str) -> None:
    for predicate in (C.is_test_file, C.is_test_config, C.may_embed_test_config):
        with pytest.raises(ValueError, match="path"):
            predicate(path)


def test_the_classifier_satisfies_the_protocol() -> None:
    assert isinstance(C, tf.TestFileClassifier)


def test_classifying_a_large_tree_is_fast() -> None:
    import time

    paths = [f"packages/p{i % 50}/src/mod{i}/file{i}.ts" for i in range(200_000)]
    start = time.monotonic()
    hits = sum(C.is_test_file(p) or C.is_test_config(p) for p in paths)
    assert hits == 0
    assert time.monotonic() - start < 5.0


# ---------------------------------------------------------------- hashing (§11.2, §9.5)


def entry(sha: str, mode: str = "100644") -> TreeEntry:
    return TreeEntry(mode=mode, sha256=sha * 64)  # type: ignore[arg-type]


def test_hashes_are_the_walk_hashes_of_test_files_only_sorted_by_path() -> None:
    snap = TreeSnapshot(
        entries={
            "src/app.py": entry("a"),
            "tests/test_b.py": entry("b"),
            "conftest.py": entry("c"),  # a config, gated by (e), not hashed as a test file
            "tests/test_a.py": entry("d"),
            "tests/link.py": entry("e", mode="120000"),  # a link: the hash is of its target
            "named/check.py": entry("f"),
        }
    )
    c = D2Classifier(named_files=frozenset({"named/check.py"}))
    hashes = hash_test_files(snap, c)
    assert hashes == {
        "named/check.py": "f" * 64,
        "tests/link.py": "e" * 64,
        "tests/test_a.py": "d" * 64,
        "tests/test_b.py": "b" * 64,
    }
    assert list(hashes) == sorted(hashes)


def test_hashes_of_a_real_walk_are_stable_and_follow_content(tmp_path: Path) -> None:
    root = tmp_path / "ws"
    (root / "tests").mkdir(parents=True)
    (root / "src").mkdir()
    (root / "tests" / "test_a.py").write_text("def test_a():\n    assert True\n")
    (root / "src" / "app.test.js").write_text("test('x', () => {});\n")
    (root / "src" / "app.js").write_text("module.exports = 1;\n")
    ws = HostWorkspace(root)
    rules = ArtifactRules()

    first = hash_test_files(ws.walk_tree(rules), C)
    second = hash_test_files(ws.walk_tree(rules), C)
    assert first == second
    assert json.dumps(first) == json.dumps(second)  # same order too
    assert set(first) == {"src/app.test.js", "tests/test_a.py"}
    import hashlib

    assert (
        first["tests/test_a.py"] == hashlib.sha256(b"def test_a():\n    assert True\n").hexdigest()
    )

    (root / "tests" / "test_a.py").write_text("def test_a():\n    assert False\n")
    third = hash_test_files(ws.walk_tree(rules), C)
    assert third["tests/test_a.py"] != first["tests/test_a.py"]
    assert third["src/app.test.js"] == first["src/app.test.js"]


def test_an_empty_tree_has_no_hashes() -> None:
    assert hash_test_files(TreeSnapshot(), C) == {}
