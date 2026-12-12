"""P2-15 (SPEC §11.2, D2): building the classifier from host-owned data.

Two inputs beyond the fixed patterns, both read from the base tree (a `TreeReader` over the
host mirror, never the workspace):
- the files jest and vitest configs point at as setup files (`setupFiles`,
  `setupFilesAfterEnv`, `globalSetup`, `globalTeardown`), read statically: configs are code,
  and the host never runs repo code (§9.5);
- the files the baseline test results name (`ParsedTests`, P2-14), which catches tests the
  patterns miss (`spec/*.js` run by mocha, a pytest `python_files = check_*.py`).
The result IDs come from the recorded P2-14 samples in `tests/fixtures/test_results/`.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from mpilot.policy.test_files import D2Classifier, hash_test_files
from mpilot.policy.test_scan import (
    MAX_CONFIG_FILES,
    ScanIssue,
    SetupScan,
    build_classifier,
    files_named_in_results,
    setup_files,
)
from mpilot.testing.doubles import DictTree
from mpilot.verify.junit import parse_junit
from mpilot.verify.results import CaseOutcome, ParsedCase, ParsedTests, ResultSource, Runner
from mpilot.verify.testlog import parse_log

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "test_results"
COMMIT = "a" * 40


def tree(files: dict[str, str]) -> DictTree:
    return DictTree(COMMIT, files)


def scan(files: dict[str, str]) -> tuple[frozenset[str], tuple[str, ...]]:
    found = setup_files(tree(files))
    return found.files, tuple(w.message for w in found.warnings)


def full(files: dict[str, str]) -> SetupScan:
    return setup_files(tree(files))


# ---------------------------------------------------------------- setup files: JSON configs


def test_package_json_jest_key() -> None:
    pkg = {
        "name": "app",
        "jest": {
            "setupFiles": ["<rootDir>/config/polyfills.js", "jest-canvas-mock"],
            "setupFilesAfterEnv": ["./src/afterEnv.ts", "@testing-library/jest-dom"],
            "globalSetup": "<rootDir>/global-setup.js",
            "globalTeardown": "./global-teardown.js",
        },
    }
    files, warnings = scan(
        {
            "package.json": json.dumps(pkg),
            "config/polyfills.js": "",
            "src/afterEnv.ts": "",
            "global-setup.js": "",
            "global-teardown.js": "",
        }
    )
    assert files == {
        "config/polyfills.js",
        "src/afterEnv.ts",
        "global-setup.js",
        "global-teardown.js",
    }
    assert warnings == ()  # packages (jest-canvas-mock, @testing-library/...) are not repo files


def test_jest_config_json_and_a_package_in_a_monorepo() -> None:
    files, _ = scan(
        {
            "jest.config.json": json.dumps({"setupFiles": ["./root-setup.js"]}),
            "root-setup.js": "",
            "packages/web/package.json": json.dumps({"jest": {"setupFiles": ["<rootDir>/s.js"]}}),
            "packages/web/s.js": "",
        }
    )
    assert files == {"root-setup.js", "packages/web/s.js"}


def test_jest_projects_inline_in_package_json() -> None:
    pkg = {"jest": {"projects": [{"setupFiles": ["<rootDir>/a/setup.js"]}, "<rootDir>/b"]}}
    files, _ = scan({"package.json": json.dumps(pkg), "a/setup.js": ""})
    assert files == {"a/setup.js"}


def test_a_literal_root_dir_moves_root_dir_paths() -> None:
    pkg = {"jest": {"rootDir": "src", "setupFiles": ["<rootDir>/setup.js"]}}
    files, _ = scan({"package.json": json.dumps(pkg), "src/setup.js": ""})
    assert files == {"src/setup.js"}


def test_broken_json_is_a_warning_not_a_crash() -> None:
    files, warnings = scan({"package.json": "{not json", "jest.config.json": "[1, 2]"})
    assert files == frozenset()
    assert any("package.json" in w for w in warnings)


# ---------------------------------------------------------------- setup files: JS/TS configs


def test_jest_config_js_module_exports() -> None:
    files, warnings = scan(
        {
            "jest.config.js": "module.exports = {\n"
            "  testEnvironment: 'jsdom',\n"
            "  setupFilesAfterEnv: ['<rootDir>/test-utils/setup.ts'],\n"
            '  globalSetup: "./scripts/db-up.js",\n'
            "};\n",
            "test-utils/setup.ts": "",
            "scripts/db-up.js": "",
        }
    )
    assert files == {"test-utils/setup.ts", "scripts/db-up.js"}
    assert warnings == ()


def test_jest_config_ts_with_path_resolve_and_join() -> None:
    files, _ = scan(
        {
            "jest.config.ts": "import path from 'path';\n"
            "import { join } from 'node:path';\n"
            "export default {\n"
            "  setupFiles: [path.resolve(__dirname, 'config', 'polyfills.ts'),"
            " join(__dirname, 'more.ts')],\n"
            "};\n",
            "config/polyfills.ts": "",
            "more.ts": "",
        }
    )
    assert files == {"config/polyfills.ts", "more.ts"}


def test_vitest_config_test_section() -> None:
    files, _ = scan(
        {
            "vitest.config.ts": "import { defineConfig } from 'vitest/config';\n"
            "export default defineConfig({\n"
            "  test: {\n"
            "    environment: 'jsdom',\n"
            "    setupFiles: './vitest.setup.ts',\n"
            "    globalSetup: [`./global-setup.ts`],\n"
            "  },\n"
            "});\n",
            "vitest.setup.ts": "",
            "global-setup.ts": "",
        }
    )
    assert files == {"vitest.setup.ts", "global-setup.ts"}


def test_vite_config_with_a_file_url() -> None:
    files, _ = scan(
        {
            "web/vite.config.mts": "import { fileURLToPath } from 'node:url';\n"
            "export default {\n"
            "  test: {\n"
            "    setupFiles: [fileURLToPath(new URL('./src/setup.ts', import.meta.url)),\n"
            "                 new URL('./src/two.ts', import.meta.url).pathname],\n"
            "  },\n"
            "};\n",
            "web/src/setup.ts": "",
            "web/src/two.ts": "",
        }
    )
    assert files == {"web/src/setup.ts", "web/src/two.ts"}


def test_vitest_workspace_inline_projects() -> None:
    files, _ = scan(
        {
            "vitest.workspace.ts": "export default [\n"
            "  'packages/*',\n"
            "  { test: { name: 'unit', setupFiles: ['./unit/setup.ts'] } },\n"
            "];\n",
            "unit/setup.ts": "",
        }
    )
    assert files == {"unit/setup.ts"}


def test_extensionless_and_directory_targets_resolve_like_node() -> None:
    files, _ = scan(
        {
            "jest.config.js": "module.exports = { setupFiles: ['./setup', './dir', './missing'] };",
            "setup.ts": "",
            "dir/index.js": "",
        }
    )
    assert files == {"setup.ts", "dir/index.js"}


def test_values_held_in_variables_are_followed() -> None:
    files, _ = scan(
        {
            "jest.config.js": "const path = require('path');  // a package: not followed\n"
            "this.count = 1;\nthis.count++;  // changes nothing the scan reads\n"
            "const setupFiles = ['./a.js'];\n"
            "const after = './b.js';\n"
            "const config = { setupFiles, setupFilesAfterEnv: [after] };\n"
            "config.globalSetup = './c.js';\n"
            "module.exports = config;\n",
            "a.js": "",
            "b.js": "",
            "c.js": "",
        }
    )
    assert files == {"a.js", "b.js", "c.js"}


def test_a_value_that_cannot_be_read_statically_is_warned() -> None:
    files, warnings = scan(
        {
            "jest.config.js": "module.exports = { setupFiles: getSetupFiles(process.env.X) };",
            "vitest.config.ts": "export default { test: { setupFiles: [`./${name}.ts`] } };",
        }
    )
    assert files == frozenset()
    assert len(warnings) == 2
    assert all("setupFiles is not a plain path" in w for w in warnings)
    assert {w.split(":")[0] for w in warnings} == {"jest.config.js", "vitest.config.ts"}


@pytest.mark.parametrize("target", ["../../etc/passwd", "/abs/x.js", "<rootDir>/../x.js"])
def test_targets_outside_the_tree_are_ignored_and_warned(target: str) -> None:
    files, warnings = scan(
        {"jest.config.js": f"module.exports = {{ setupFiles: ['{target}'] }};", "x.js": ""}
    )
    assert files == frozenset()
    assert len(warnings) == 1
    assert "outside" in warnings[0]


def test_a_syntax_error_still_yields_what_can_be_read() -> None:
    files, _ = scan(
        {
            "jest.config.js": "module.exports = { setupFiles: ['./ok.js'], oops: [ };",
            "ok.js": "",
        }
    )
    assert files == {"ok.js"}


def test_an_unreadable_config_is_warned() -> None:
    class Unreadable(DictTree):
        def read_text(self, rel_path: str) -> str | None:
            return None

    found = setup_files(Unreadable(COMMIT, {"jest.config.js": "x", "package.json": "{}"}))
    assert found.files == frozenset()
    assert any(
        "jest.config.js" in w.message and "could not be read" in w.message for w in found.warnings
    )
    assert all(w.kind is ScanIssue.UNREADABLE and w.blocking for w in found.warnings)


def test_package_json_files_without_a_jest_key_are_not_warned_about() -> None:
    _, warnings = scan({"package.json": json.dumps({"name": "x", "scripts": {"test": "vitest"}})})
    assert warnings == ()


def test_only_so_many_config_files_are_read() -> None:
    files = {
        f"p{i:04}/package.json": json.dumps({"jest": {"setupFiles": ["./s.js"]}})
        for i in range(MAX_CONFIG_FILES + 5)
    }
    files |= {f"p{i:04}/s.js": "" for i in range(MAX_CONFIG_FILES + 5)}
    found = setup_files(tree(files))
    assert len(found.files) == MAX_CONFIG_FILES
    (cap,) = [w for w in found.warnings if w.kind is ScanIssue.TOO_MANY]
    assert str(MAX_CONFIG_FILES) in cap.message
    assert cap.blocking


def test_files_under_node_modules_are_never_read_as_configs() -> None:
    files, _ = scan(
        {
            "node_modules/lib/package.json": json.dumps({"jest": {"setupFiles": ["./x.js"]}}),
            "node_modules/lib/x.js": "",
        }
    )
    assert files == frozenset()


# ---------------------------------------------------------------- files named in results


def parsed(runner: Runner, *cases: tuple[str, str | None]) -> ParsedTests:
    return ParsedTests(
        runner=runner,
        source=ResultSource.JUNIT,
        cases=tuple(ParsedCase(test_id=i, outcome=CaseOutcome.PASSED, file=f) for i, f in cases),
    )


def test_pytest_ids_map_back_to_their_modules() -> None:
    paths = frozenset(
        {"tests/test_sample.py", "tests/pkg/test_mod.py", "tests/test_broken.py", "src/app.py"}
    )
    results = parse_junit((FIXTURES / "pytest-junit.xml").read_bytes(), Runner.PYTEST)
    coll = parse_junit((FIXTURES / "pytest-collection-error.xml").read_bytes(), Runner.PYTEST)
    assert files_named_in_results([results, coll], paths) == {
        "tests/test_sample.py",
        "tests/pkg/test_mod.py",
        "tests/test_broken.py",
    }


def test_pytest_xunit1_files_are_used_directly() -> None:
    paths = frozenset({"tests/test_sample.py", "tests/pkg/test_mod.py"})
    results = parse_junit((FIXTURES / "pytest-xunit1.xml").read_bytes(), Runner.PYTEST)
    assert files_named_in_results([results], paths) == paths


def test_a_custom_python_files_pattern_is_caught_by_name() -> None:
    """`python_files = check_*.py`: no D2 pattern matches, the results do."""
    paths = frozenset({"checks/check_api.py", "checks/helpers.py"})
    results = parsed(
        Runner.PYTEST,
        ("checks.check_api::test_get", None),
        ("checks.check_api.TestK::test_x[1]", None),
    )
    assert files_named_in_results([results], paths) == {"checks/check_api.py"}


def test_a_pytest_rootdir_below_the_repo_root_is_found_by_suffix() -> None:
    paths = frozenset({"backend/tests/test_a.py", "frontend/x.js"})
    results = parsed(Runner.PYTEST, ("tests.test_a::test_x", None))
    assert files_named_in_results([results], paths) == {"backend/tests/test_a.py"}


def test_an_ambiguous_suffix_names_every_candidate() -> None:
    paths = frozenset({"a/tests/test_x.py", "b/tests/test_x.py"})
    results = parsed(Runner.PYTEST, ("tests.test_x::t", None))
    assert files_named_in_results([results], paths) == paths


def test_the_longest_module_prefix_wins() -> None:
    paths = frozenset({"tests.py", "tests/test_a.py"})
    results = parsed(Runner.PYTEST, ("tests.test_a::t", None))
    assert files_named_in_results([results], paths) == {"tests/test_a.py"}


def test_unittest_ids_from_the_recorded_log_map_to_modules() -> None:
    results = parse_log((FIXTURES / "unittest-v-py3.12.stderr").read_text(encoding="utf-8"))
    paths = frozenset({"tests/__init__.py", "tests/test_things.py", "tests/test_import_error.py"})
    assert files_named_in_results([results], paths) == {
        "tests/test_things.py",
        "tests/test_import_error.py",  # named by its import error (_FailedTest)
    }


@pytest.mark.parametrize(
    ("fixture", "runner"),
    [
        ("vitest-junit.xml", Runner.VITEST),
        ("jest-junit-configured.xml", Runner.JEST),
    ],
)
def test_js_results_name_their_files(fixture: str, runner: Runner) -> None:
    paths = frozenset(
        {
            "tests/math.test.js",
            "tests/green.test.js",
            "tests/broken.test.js",
            "tests/sub/unicode.test.js",
            "src/index.js",
        }
    )
    results = parse_junit((FIXTURES / fixture).read_bytes(), runner)
    assert files_named_in_results([results], paths) == paths - {"src/index.js"}


def test_mocha_suites_name_their_file_and_the_root_suite_names_none() -> None:
    results = parse_junit((FIXTURES / "mocha-junit.xml").read_bytes(), Runner.MOCHA)
    paths = frozenset({"test/math.spec.js", "spec/other.js"})
    assert files_named_in_results([results], paths) == {"test/math.spec.js"}


def test_a_js_file_relative_to_a_package_root_is_found_by_suffix() -> None:
    paths = frozenset({"packages/web/src/a.test.js"})
    results = parsed(Runner.JEST, ("src/a.test.js › x", "src/a.test.js"))
    assert files_named_in_results([results], paths) == paths


def test_names_outside_the_tree_are_ignored() -> None:
    paths = frozenset({"tests/test_a.py"})
    results = parsed(
        Runner.VITEST,
        ("nowhere.test.js > x", "nowhere.test.js"),
        ("tests/test_a.py > y", "tests/test_a.py"),
    )
    pyres = parsed(Runner.PYTEST, ("does.not.exist::t", None))
    assert files_named_in_results([results, pyres], paths) == {"tests/test_a.py"}


def test_a_suffix_match_respects_path_boundaries() -> None:
    paths = frozenset({"xtests/test_a.py"})
    results = parsed(Runner.PYTEST, ("tests.test_a::t", None))
    assert files_named_in_results([results], paths) == frozenset()


# ---------------------------------------------------------------- the whole build


def test_build_classifier_combines_patterns_setup_files_and_results() -> None:
    base = tree(
        {
            "package.json": json.dumps({"jest": {"setupFiles": ["<rootDir>/config/env.js"]}}),
            "config/env.js": "",
            "spec/widget.js": "",
            "src/widget.js": "",
            "tests/test_a.py": "",
        }
    )
    results = parsed(Runner.MOCHA, ("widget works", "spec/widget.js"))
    build = build_classifier(base, [results])
    c = build.classifier
    assert c.is_test_file("config/env.js")
    assert c.is_test_file("spec/widget.js")
    assert c.is_test_file("tests/test_a.py")
    assert not c.is_test_file("src/widget.js")
    assert build.warnings == ()


def test_rebuilding_from_the_recorded_hashes_gives_the_same_classifier() -> None:
    """On resume the baseline's results are gone but `Baseline.test_file_hashes` is stored:
    passing its keys as `named` rebuilds a classifier that answers the same."""
    base = tree(
        {
            "package.json": json.dumps({"jest": {"setupFiles": ["./setup.js"]}}),
            "setup.js": "",
            "checks/check_api.py": "",
            "tests/test_a.py": "",
            "src/app.py": "",
        }
    )
    results = parsed(Runner.PYTEST, ("checks.check_api::t", None))
    first = build_classifier(base, [results]).classifier
    hashes = hash_test_files(base.snapshot(), first)
    again = build_classifier(base, named=hashes).classifier
    for path in base.paths():
        assert again.is_test_file(path) == first.is_test_file(path)
    assert set(hashes) == {"setup.js", "checks/check_api.py", "tests/test_a.py"}


def test_named_paths_not_in_the_tree_are_dropped_with_a_warning() -> None:
    build = build_classifier(tree({"a.py": ""}), named=["gone/test_x.py"])
    assert build.classifier == D2Classifier()
    (warning,) = build.warnings
    assert "gone/test_x.py" in warning.message
    assert warning.kind is ScanIssue.NAMED_MISSING
    assert not warning.blocking
    assert build.blocking == ()


# ---------------------------------------------------------------- value shapes, one by one


def test_quoted_keys_ts_casts_and_parentheses() -> None:
    files, warnings = scan(
        {
            "jest.config.ts": "export default {\n"
            "  'setupFiles': (['./a.ts'] as string[]),\n"
            '  "globalSetup": ("./b.ts"),\n'
            "  setupFilesAfterEnv: ['./c.ts'] satisfies string[],\n"
            "  [computedKey]: ['./ignored.ts'],\n"
            "};\n",
            "a.ts": "",
            "b.ts": "",
            "c.ts": "",
            "ignored.ts": "",
        }
    )
    assert files == {"a.ts", "b.ts", "c.ts"}
    assert warnings == ()


@pytest.mark.parametrize(
    ("value", "snippet"),
    [
        ("files", "files"),  # an identifier the file does not declare
        ("config.files", "config.files"),  # a member other than .pathname
        ("path.resolve(__dirname, dir)", "path.resolve(__dirname, dir)"),
        ("new Foo('./a.js')", "new Foo"),
        ("new URL('./a.js', base)", "new URL"),
        ("a", "a"),  # const a = b; const b = a;: followed only so far
    ],
)
def test_values_that_need_running_are_reported(value: str, snippet: str) -> None:
    files, warnings = scan(
        {
            "jest.config.js": "let unset;\nconst { x } = y;\nconst a = b;\nconst b = a;\n"
            "unset = 1;\n"
            f"module.exports = {{ setupFiles: {value} }};\n",
            "a.js": "",
        }
    )
    assert files == frozenset()
    assert any("setupFiles" in w and snippet in w for w in warnings), warnings


def test_path_resolve_without_dirname_is_relative_to_the_root() -> None:
    files, _ = scan(
        {
            "web/jest.config.js": "module.exports = { setupFiles: [path.resolve('setup.js')] };",
            "web/setup.js": "",
        }
    )
    assert files == {"web/setup.js"}


def test_a_literal_root_dir_in_a_js_config() -> None:
    files, _ = scan(
        {
            "jest.config.js": "module.exports = "
            "{ rootDir: 'src', setupFiles: ['<rootDir>/s.js'] };",
            "src/s.js": "",
        }
    )
    assert files == {"src/s.js"}


def test_a_root_dir_outside_the_tree_is_dropped() -> None:
    files, _ = scan(
        {
            "jest.config.js": "module.exports = "
            "{ rootDir: '/abs', setupFiles: ['<rootDir>/s.js'] };",
            "s.js": "",
        }
    )
    assert files == {"s.js"}  # the root falls back to the config's own directory


def test_the_current_directory_is_not_a_setup_file() -> None:
    files, warnings = scan(
        {"jest.config.js": "module.exports = { setupFiles: ['.'] };", "a.js": ""}
    )
    assert files == frozenset()
    assert warnings == ()


def test_very_deep_json_is_not_followed_forever() -> None:
    deep: dict[str, object] = {"setupFiles": ["./deep.js"]}
    for _ in range(80):
        deep = {"projects": [deep]}
    found = full({"jest.config.json": json.dumps(deep), "deep.js": ""})
    assert found.files == frozenset()  # past the depth cap nothing is read, and it blocks
    (warning,) = found.warnings
    assert (warning.kind, warning.blocking) == (ScanIssue.TOO_DEEP, True)


def test_names_that_are_not_paths_or_have_no_file_name_nothing() -> None:
    paths = frozenset({"b.js", "test/x.spec.js"})
    results = [
        parsed(Runner.JEST, ("a/../b.js › t", "a/../b.js")),
        parsed(Runner.MOCHA, ("suite title", None)),
        parsed(Runner.JEST, ("no separator here", None)),
    ]
    assert files_named_in_results(results, paths) == frozenset()


def test_a_js_id_without_a_file_still_names_its_file() -> None:
    paths = frozenset({"tests/a.test.js", "src/b.test.ts"})
    results = [
        parsed(Runner.JEST, ("tests/a.test.js › suite › t", None)),
        parsed(Runner.VITEST, ("src/b.test.ts > t", None)),
    ]
    assert files_named_in_results(results, paths) == paths


def test_dirname_means_the_config_directory_even_with_a_root_dir() -> None:
    files, _ = scan(
        {
            "jest.config.js": "module.exports = { rootDir: 'src', "
            "setupFiles: [path.resolve(__dirname, 'setup.js')] };",
            "setup.js": "",
            "src/setup.js": "",
        }
    )
    assert files == {"setup.js"}


def test_only_the_jest_key_of_package_json_is_read() -> None:
    pkg = {
        "root": "elsewhere",
        "other-tool": {"setupFiles": ["./x.js"]},
        "jest": {"setupFiles": ["./y.js"]},
    }
    files, _ = scan({"package.json": json.dumps(pkg), "x.js": "", "y.js": ""})
    assert files == {"y.js"}


# ---------------------------------------------------------------- review findings (B1, B2, H1-H3)


def test_a_self_referencing_constant_cannot_hang_the_scan() -> None:
    """B1: `const a = [a, a, ...]` grew as b**5 values; now a cycle is unread at once."""
    import time

    source = "const a = [" + ", ".join(["a"] * 40) + "];\nmodule.exports = { setupFiles: a };"
    start = time.monotonic()
    found = full({"jest.config.js": source})
    assert time.monotonic() - start < 2.0
    assert found.files == frozenset()
    assert found.warnings
    assert all(w.blocking for w in found.warnings)


def test_a_value_explosion_through_constants_is_capped_and_blocks() -> None:
    import time

    lines = ["const a = [" + ", ".join(["'./x.js'"] * 10) + "];"]
    for name, prev in (("b", "a"), ("c", "b"), ("d", "c"), ("e", "d")):
        lines.append(f"const {name} = [" + ", ".join([prev] * 10) + "];")
    lines.append("module.exports = { setupFiles: e };")
    start = time.monotonic()
    found = full({"jest.config.js": "\n".join(lines), "x.js": ""})
    assert time.monotonic() - start < 2.0
    (warning,) = found.warnings
    assert (warning.kind, warning.blocking) == (ScanIssue.TOO_DEEP, True)
    assert "in one option" in warning.message  # stopped while building the list, not after


def test_constants_are_evaluated_once_however_often_they_are_used() -> None:
    """Empty arrays fanned out never reach the value cap, so only the memo bounds the work:
    without it this is 300**3 lookups."""
    import time

    lines = ["const a = [];"]
    for name, prev in (("b", "a"), ("c", "b"), ("d", "c")):
        lines.append(f"const {name} = [" + ", ".join([prev] * 300) + "];")
    lines.append("module.exports = { setupFiles: d };")
    start = time.monotonic()
    found = full({"jest.config.js": "\n".join(lines)})
    assert time.monotonic() - start < 2.0
    assert (found.files, found.warnings) == (frozenset(), ())


def test_nesting_past_the_depth_cap_blocks_long_before_python_would_fail() -> None:
    source = "module.exports = { setupFiles: " + "[" * 40 + "'./x.js'" + "]" * 40 + " };"
    (warning,) = full({"jest.config.js": source, "x.js": ""}).warnings
    assert warning.kind is ScanIssue.TOO_DEEP
    assert "nested deeper than 32" in warning.message


def test_deep_nesting_cannot_crash_the_scan() -> None:
    """B2: 3,000 nested arrays raised RecursionError from the JS path."""
    source = "module.exports = { setupFiles: " + "[" * 3000 + "'./x.js'" + "]" * 3000 + " };"
    found = full({"jest.config.js": source, "x.js": ""})
    (warning,) = found.warnings
    assert (warning.kind, warning.blocking) == (ScanIssue.TOO_DEEP, True)


@pytest.mark.parametrize(
    ("source", "kind"),
    [
        ("module.exports = { setupFiles: getFiles() };", ScanIssue.UNREAD_VALUE),
        (
            "module.exports = { setupFiles: [...base.setupFiles, './x.js'] };",
            ScanIssue.UNREAD_VALUE,
        ),
        ("delete config['setupFiles'];\nmodule.exports = config;", ScanIssue.UNREAD_MENTION),
        ("module.exports = { rootDir: computeRoot() };", ScanIssue.UNREAD_VALUE),
    ],
)
def test_what_cannot_be_read_blocks(source: str, kind: ScanIssue) -> None:
    """H1: a setup file that may have been missed is never only a note."""
    build = build_classifier(tree({"jest.config.js": source, "x.js": ""}))
    assert kind in {w.kind for w in build.blocking}


def test_what_is_not_a_repo_file_does_not_block_but_a_missing_target_does() -> None:
    """P2-15c: the runner fails on a missing setup file, so in a green baseline a missing
    target means the scan resolved the name wrongly and may have missed the real file."""
    found = full(
        {
            "jest.config.js": "module.exports = "
            "{ setupFiles: ['../out.js', './missing.js', 'pkg'] };",
        }
    )
    assert {(w.kind, w.blocking) for w in found.warnings} == {
        (ScanIssue.OUTSIDE, False),
        (ScanIssue.MISSING, True),
    }


def test_a_config_that_is_itself_a_test_fixture_never_blocks() -> None:
    """Fixture configs under tests/ are test files: every change to them is gated already."""
    found = full(
        {
            "tests/fixtures/app/jest.config.js": "module.exports = { setupFiles: getIt() };",
            "tests/fixtures/broken/package.json": "{not json",
        }
    )
    assert len(found.warnings) == 2
    assert not any(w.blocking for w in found.warnings)


def test_a_push_onto_a_setup_option_is_read() -> None:
    """H2: `config.setupFiles.push(...)` produced neither a value nor a warning."""
    files, warnings = scan(
        {
            "jest.config.js": "const config = { setupFiles: ['./a.js'] };\n"
            "config.setupFiles.push('./b.js');\n"
            "config['setupFilesAfterEnv'] = ['./c.js'];\n"
            "module.exports = config;\n",
            "a.js": "",
            "b.js": "",
            "c.js": "",
        }
    )
    assert files == {"a.js", "b.js", "c.js"}
    assert warnings == ()


def test_a_root_dir_built_with_path_resolve_is_read() -> None:
    """H2: a root given as an expression was silently ignored."""
    files, _ = scan(
        {
            "packages/a/jest.config.js": "module.exports = { "
            "rootDir: path.resolve(__dirname, '..'), setupFiles: ['<rootDir>/shared/setup.js'] };",
            "packages/shared/setup.js": "",
        }
    )
    assert files == {"packages/shared/setup.js"}


def test_the_config_directory_stays_a_base_when_a_project_sets_its_own_root() -> None:
    """H2: one `rootDir` anywhere (here a nested project's) used to drop the config's own
    directory as a base for every `<rootDir>` name."""
    files, _ = scan(
        {
            "jest.config.js": "module.exports = {\n"
            "  setupFiles: ['<rootDir>/top.js'],\n"
            "  projects: [{ rootDir: 'sub', setupFiles: ['<rootDir>/inner.js'] }],\n"
            "};\n",
            "top.js": "",
            "sub/inner.js": "",
        }
    )
    assert files == {"top.js", "sub/inner.js"}


def test_a_preset_and_a_required_base_config_are_followed() -> None:
    found = full(
        {
            "jest.config.js": "const base = require('./config/jest.base');\n"
            "module.exports = { ...base, preset: './presets/web' };\n",
            "config/jest.base.js": "module.exports = { setupFiles: ['<rootDir>/../polyfill.js'] };",
            "presets/web/jest-preset.json": json.dumps({"setupFilesAfterEnv": ["./after.js"]}),
            "presets/web/after.js": "",
            "polyfill.js": "",
        }
    )
    assert found.configs == {"config/jest.base.js", "presets/web/jest-preset.json"}
    assert found.files == {"polyfill.js", "presets/web/after.js"}
    assert found.warnings == ()


def test_vitest_imports_are_followed_but_embedding_files_stay_embedding() -> None:
    found = full(
        {
            "vitest.config.ts": "import { defineConfig, mergeConfig } from 'vitest/config';\n"
            "import viteConfig from './vite.config';\n"
            "import shared from './vitest.shared';\n"
            "import pkg from './package.json';\n"
            "export default mergeConfig(viteConfig, shared);\n",
            "vite.config.ts": "import app from './src/app-plugin';\n"
            "export default { plugins: [app] };",
            "vitest.shared.ts": "export default { test: { setupFiles: ['./setup.ts'] } };",
            "setup.ts": "",
            "package.json": json.dumps({"name": "x"}),
            "src/app-plugin.ts": "",
        }
    )
    assert found.configs == {"vitest.shared.ts"}  # not vite.config.ts, package.json or app code
    assert found.files == {"setup.ts"}


def test_followed_imports_stop_after_two_hops() -> None:
    found = full(
        {
            "jest.config.js": "require('./a.js');",
            "a.js": "require('./b.js');",
            "b.js": "require('./c.js');",
            "c.js": "module.exports = { setupFiles: ['./never.js'] };",
            "never.js": "",
        }
    )
    assert found.configs == {"a.js", "b.js"}
    assert found.files == frozenset()
    (warning,) = found.warnings
    assert (warning.kind, warning.path, warning.blocking) == (ScanIssue.TOO_FAR, "b.js", True)


def test_a_package_preset_is_not_a_repo_file() -> None:
    found = full({"jest.config.js": "module.exports = { preset: 'ts-jest' };"})
    assert (found.configs, found.files, found.warnings) == (frozenset(), frozenset(), ())


def test_the_build_classifies_followed_configs() -> None:
    build = build_classifier(
        tree(
            {
                "jest.config.js": "module.exports = { preset: '<rootDir>/tools/base.js' };",
                "tools/base.js": "module.exports = {};",
                "config/other.js": "",
            }
        )
    )
    assert build.classifier.is_test_config("tools/base.js")  # no config-like name: followed
    assert not build.classifier.is_test_config("config/other.js")


def test_a_jest_preset_file_is_read_even_when_nothing_points_at_it() -> None:
    files, _ = scan(
        {
            "presets/jest-preset.js": "module.exports = { setupFiles: ['./s.js'] };",
            "presets/s.js": "",
        }
    )
    assert files == {"presets/s.js"}


def test_jest_environment_resolver_and_sequencer_files_are_test_code() -> None:
    files, _ = scan(
        {
            "jest.config.js": "module.exports = { testEnvironment: './env.js', "
            "snapshotResolver: './resolver.js', testSequencer: './sequencer.js' };",
            "env.js": "",
            "resolver.js": "",
            "sequencer.js": "",
        }
    )
    assert files == {"env.js", "resolver.js", "sequencer.js"}


def test_config_names_are_found_whatever_their_case() -> None:
    files, _ = scan({"Jest.Config.JS": "module.exports = { setupFiles: ['./a.js'] };", "a.js": ""})
    assert files == {"a.js"}


def test_a_warning_prints_as_its_message() -> None:
    (warning,) = full({"jest.config.js": "module.exports = { setupFiles: f() };"}).warnings
    assert str(warning) == warning.message


def test_the_value_cap_counts_every_option_of_a_config() -> None:
    names = ", ".join(f"'./f{i}.js'" for i in range(600))
    source = f"module.exports = {{ setupFiles: [{names}], setupFilesAfterEnv: [{names}] }};"
    (warning,) = full({"jest.config.js": source}).warnings
    assert warning.kind is ScanIssue.TOO_DEEP
    assert "values" in warning.message


def test_a_preset_in_package_json_is_followed() -> None:
    pkg = {"jest": {"preset": "./tools/jest-preset.js"}}
    found = full(
        {
            "package.json": json.dumps(pkg),
            "tools/jest-preset.js": "module.exports = { setupFiles: ['./s.js'] };",
            "tools/s.js": "",
        }
    )
    assert found.configs == {"tools/jest-preset.js"}
    assert found.files == {"tools/s.js"}


def test_comments_inside_values_are_skipped() -> None:
    files, warnings = scan(
        {
            "jest.config.js": "module.exports = { setupFiles: [\n"
            "  // the polyfills first\n"
            "  './a.js', /* then */ './b.js',\n"
            "  require.resolve(/* here */ './c.js'),\n"
            "] };\n"
            "require('./two-args', 'x');\n",
            "a.js": "",
            "b.js": "",
            "c.js": "",
            "two-args.js": "",
        }
    )
    assert files == {"a.js", "b.js", "c.js"}
    assert warnings == ()


def test_presets_stop_after_two_hops_and_a_missing_one_is_reported() -> None:
    """Files found by name are always read; the hop limit is for files only a preset or an
    import leads to (here `base.js`, a name the scan does not look for)."""
    found = full(
        {
            "jest.config.js": "module.exports = "
            "{ preset: './p1/base.js', setupFiles: ['./s0.js'] };",
            "p1/base.js": "module.exports = { preset: '../p2/base.js', setupFiles: ['./s1.js'] };",
            "p2/base.js": "module.exports = { preset: '../p3/base.js', setupFiles: ['./s2.js'] };",
            "p3/base.js": "module.exports = { setupFiles: ['./s3.js'] };",
            "vitest.config.ts": "export default { test: {} };\nimport './missing-shared';\n",
            "s0.js": "",
            "p1/s1.js": "",
            "p2/s2.js": "",
            "p3/s3.js": "",
        }
    )
    assert found.configs == {"p1/base.js", "p2/base.js"}
    assert found.files == {"s0.js", "p1/s1.js", "p2/s2.js"}
    kinds = {w.kind: w.blocking for w in found.warnings}
    assert kinds == {ScanIssue.MISSING: True, ScanIssue.TOO_FAR: True}  # p3 is never silent


# ---------------------------------------------------------------- second review (#1-#8)


@pytest.mark.parametrize(
    "source",
    [
        # #2: a constant changed after its declaration is not what the declaration says
        "const setupFiles = ['./a.js'];\nsetupFiles.push('./b.js');\n"
        "module.exports = { setupFiles };",
        "let files = [];\nif (process.env.CI) files = ['./b.js'];\n"
        "module.exports = { setupFiles: files };",
        "const files = ['./a.js'];\nfunction f() { const files = ['./b.js']; return files; }\n"
        "module.exports = { setupFiles: files };",  # shadowed: two declarations
        "var files = ['./a.js'];\nmodule.exports = { setupFiles: files };",
        "const files = ['./a.js'];\nfiles[1] = './b.js';\nmodule.exports = { setupFiles: files };",
        "const files = ['./a.js'];\nfiles += ',./b.js';\nmodule.exports = { setupFiles: files };",
        "const files = ['./a.js'];\nfiles++;\nmodule.exports = { setupFiles: files };",
    ],
)
def test_a_constant_that_may_have_changed_is_not_read_and_blocks(source: str) -> None:
    build = build_classifier(tree({"jest.config.js": source, "a.js": "", "b.js": ""}))
    assert build.classifier.setup_files == frozenset()
    assert ScanIssue.UNREAD_VALUE in {w.kind for w in build.blocking}


def test_many_roots_are_capped_quickly() -> None:
    """#3: 3,000 root pairs of 1,000 strings each took 102 s; roots count against the cap."""
    import time

    roots = "[" + ", ".join(f"'r{i}'" for i in range(400)) + "]"
    source = (
        "const r = "
        + roots
        + ";\nmodule.exports = { projects: ["
        + ", ".join(["{ root: r }"] * 50)
        + "], setupFiles: ['<rootDir>/s.js'] };"
    )
    start = time.monotonic()
    found = full({"vitest.config.js": source, "s.js": ""})
    assert time.monotonic() - start < 2.0
    assert ScanIssue.TOO_DEEP in {w.kind for w in found.warnings}


@pytest.mark.parametrize("bad", ["/abs/x.py", "../x.py", "a//b.py"])
def test_a_bad_named_path_is_reported_not_a_crash(bad: str) -> None:
    """#8: such keys could come from a stored `Baseline.test_file_hashes`."""
    build = build_classifier(tree({"a.py": ""}), named=[bad])
    (warning,) = build.warnings
    assert warning.kind is ScanIssue.NAMED_MISSING
    assert build.classifier == D2Classifier()


def test_a_real_config_under_test_still_blocks_only_fixtures_do_not() -> None:
    """#1: `jest -c test/jest.config.js` is a real config; only fixture-data folders are
    exempt."""
    source = "module.exports = { rootDir: '..', setupFiles: [process.env.SETUP] };"
    found = full(
        {
            "test/jest.config.js": source,
            "tests/fixtures/app/jest.config.js": source,
            "pkg/__fixtures__/jest.config.js": source,
            "e2e/testdata/jest.config.js": source,
        }
    )
    blocking = {w.path for w in found.warnings if w.blocking}
    assert blocking == {"test/jest.config.js"}


@pytest.mark.parametrize(
    "root",
    ["__dirname", "path.resolve(__dirname)", "path.join(__dirname)", "import.meta.dirname"],
)
def test_the_config_directory_spelled_in_code_is_a_readable_root(root: str) -> None:
    """#4: `rootDir: __dirname` is common and readable; it must not block."""
    found = full(
        {
            "web/jest.config.js": f"module.exports = {{ rootDir: {root}, "
            "setupFiles: ['<rootDir>/s.js'] };",
            "web/s.js": "",
        }
    )
    assert found.files == {"web/s.js"}
    assert found.warnings == ()


def test_ts_jest_reading_tsconfig_is_not_test_config() -> None:
    """#5: `tsc --init` writes comments into tsconfig.json; it is never a jest config."""
    found = full(
        {
            "jest.config.js": "const { compilerOptions } = require('./tsconfig.json');\n"
            "module.exports = { preset: 'ts-jest' };",
            "tsconfig.json": '{\n  // comments are allowed here\n  "compilerOptions": {}\n}',
        }
    )
    assert (found.configs, found.warnings) == (frozenset(), ())


# ---------------------------------------------------------------- computed imports (P2-15b review)


def test_a_computed_import_that_can_be_read_is_followed() -> None:
    found = full(
        {
            "jest.config.js": (
                "const path = require('path');\n"
                "const name = './b.js';\n"
                "module.exports = { ...require(path.join(__dirname, 'a.js')), ...require(name) };"
            ),
            "a.js": "module.exports = { setupFiles: ['<rootDir>/sa.js'] };",
            "b.js": "module.exports = { setupFiles: ['<rootDir>/sb.js'] };",
            "sa.js": "",
            "sb.js": "",
        }
    )
    assert found.files == {"sa.js", "sb.js"}
    assert found.configs == {"a.js", "b.js"}
    assert [w for w in found.warnings if w.blocking] == []


def test_a_computed_import_of_a_package_name_is_not_followed() -> None:
    found = full({"jest.config.js": "const n = 'ts-jest/presets';\nmodule.exports = require(n);"})
    assert (found.configs, found.warnings) == (frozenset(), ())


@pytest.mark.parametrize(
    "call",
    ["require(`./cfg/${env}.js`)", "require(pick())", "import(base + '.js')"],
)
def test_a_computed_import_that_cannot_be_read_blocks(call: str) -> None:
    found = full({"jest.config.js": f"module.exports = {call};"})
    [warning] = found.warnings
    assert (warning.kind, warning.key, warning.blocking) == (
        ScanIssue.UNREAD_VALUE,
        "import",
        True,
    )


def test_a_computed_import_in_a_vite_config_is_app_code_and_not_followed() -> None:
    found = full(
        {
            "vite.config.ts": "export default { ...require(pick()), ...require('./app.js') };",
            "app.js": "module.exports = { setupFiles: load() };",
        }
    )
    assert found.configs == frozenset()  # neither import is followed
    # P2-15g: a vite export built from spreads blocks, since its test section may be in them
    assert [(w.kind, w.key) for w in found.warnings] == [(ScanIssue.UNREAD_MENTION, "test")]


def test_both_branches_of_a_conditional_count() -> None:
    files, warnings = scan(
        {
            "jest.config.js": (
                "module.exports = { setupFiles: [ci ? './ci-setup.js' : './setup.js'],\n"
                "  ...require(ci ? './a.js' : './b.js') };"
            ),
            "ci-setup.js": "",
            "setup.js": "",
            "a.js": "",
            "b.js": "",
        }
    )
    assert (files, warnings) == ({"ci-setup.js", "setup.js"}, ())
    assert full(
        {
            "jest.config.js": "module.exports = require(ci ? './a.js' : './b.js');",
            "a.js": "",
            "b.js": "",
        }
    ).configs == {"a.js", "b.js"}


def test_a_conditional_with_an_unreadable_branch_blocks() -> None:
    [warning] = full(
        {"jest.config.js": "module.exports = { setupFiles: [ci ? f() : './s.js'] };", "s.js": ""}
    ).warnings
    assert (warning.kind, warning.blocking) == (ScanIssue.UNREAD_VALUE, True)


@pytest.mark.parametrize(
    "text",
    ["export { default } from './base.mjs';", "export * from './base.mjs';"],
)
def test_a_config_re_exporting_a_module_follows_it(text: str) -> None:
    tree = {
        "jest.config.mjs": text,
        "base.mjs": "export default { setupFiles: ['./s.js'] };",
        "s.js": "",
    }
    found = full(tree)
    assert (found.configs, found.files) == ({"base.mjs"}, {"s.js"})


@pytest.mark.parametrize(
    ("spec", "local"),
    [
        ("@org/base", True),
        ("@org/base/jest", True),
        ("base-cfg", True),
        ("base-cfg/x", True),
        ("@org/other", False),
        ("ts-jest", False),
        ("node:path", False),
    ],
)
def test_a_config_importing_a_package_of_this_repo_with_no_entry_blocks(
    spec: str, local: bool
) -> None:
    # the packages hold no code in the tree (a build output): what they load cannot be read
    found = full(
        {
            "packages/a/package.json": json.dumps({"name": "@org/base"}),
            "packages/b/package.json": json.dumps({"name": "base-cfg"}),
            "jest.config.js": f"const b = require('{spec}');\nmodule.exports = b;",
        }
    )
    assert found.workspace_imports == ({"jest.config.js"} if local else frozenset())
    assert [(w.kind, w.blocking) for w in found.warnings] == (
        [(ScanIssue.WORKSPACE_IMPORT, True)] if local else []
    )


@pytest.mark.parametrize(
    "call",
    [
        "require(path.resolve('config/jest.base.js'))",  # resolved from the working directory
        "require(path.join('config', 'jest.base'))",  # no extension, but config/ is a repo dir
        "require(name)",  # const name = 'config/jest.base'
        "require(path.resolve('generated/setup.js'))",  # not in the tree: still a path
    ],
)
def test_a_computed_name_that_may_be_a_repo_path_blocks(call: str) -> None:
    found = full(
        {
            "jest.config.js": (
                "const path = require('path');\nconst name = 'config/jest.base';\n"
                f"module.exports = {call};"
            ),
            "config/jest.base.js": "module.exports = { setupFiles: load() };",
        }
    )
    assert [(w.kind, w.key, w.blocking) for w in found.warnings] == [
        (ScanIssue.UNREAD_VALUE, "import", True)
    ]


def test_a_module_shared_through_a_later_path_gets_both_runners() -> None:
    # shared.js is reached from jest first (and passes jest on to child.js) before vitest
    # reaches it through mid.js: child.js must end up with both runners, so no jest waiver.
    found = full(
        {
            "jest.config.js": "module.exports = require('./shared.js');",
            "vitest.config.mjs": "import m from './mid.js'; export default m;",
            "mid.js": "module.exports = require('./shared.js');",
            "shared.js": "module.exports = require('./child.js');",
            "child.js": "module.exports = { setupFiles: load() };",
        }
    )
    [warning] = [w for w in found.warnings if w.path == "child.js"]
    assert (warning.kind, warning.runner) == (ScanIssue.UNREAD_VALUE, None)
