"""P2-15e (SPEC §11.2, D2): mocha's configs, jest's environment docblock, coverage reporters.

Each loader names files that run as test code, so each is classified or the scan blocks.
The rules follow what the real tools did (checked with mocha 11.8.0, jest 29.7.0 and vitest
3.2.7):

- mocha finds `.mocharc.{cjs,js,yaml,yml,jsonc,json}` and package.json's `mocha` key by
  walking up from the directory it runs in, and resolves `require`, `file`, `spec`, a `ui` or
  `reporter` path, `node-option` loaders and node's own `import`/`loader` from that directory,
  never from the config's; it splits `require`, `file` and `node-option` on commas and tries a
  spec with its extensions; `extends` is followed only when it looks like a JSON path (yargs),
  from the run directory, and a nested one from the file that holds it; npm and yarn pass a
  script's arguments on to it.
- jest reads `@jest-environment` from the block comment that opens a test file (jest-docblock:
  after a byte-order mark, a value on the next line, a `//` comment dropped) and resolves a
  path from the project root (`<rootDir>`), not from the test file.
- vitest takes a name (`[\\w-]+`) after `@vitest-environment` or `@jest-environment` anywhere
  in the file, and a config's `test.environment`; a name not its own loads the package
  `vitest-environment-<name>` or else `<root>/<name>`.
- a jest coverage reporter given as a relative or `<rootDir>` path fails to load without
  failing the run; an absolute path (built from `__dirname`), a package, or a relative path
  that climbs out of `node_modules/istanbul-reports/lib` loads.
"""

from __future__ import annotations

import json
import time

import pytest

from mpilot.policy import test_scan
from mpilot.policy.runner_config import parse_jest_show_config
from mpilot.policy.test_scan import ScanIssue, SetupScan, build_classifier, setup_files
from mpilot.testing.doubles import DictTree

COMMIT = "a" * 40


def full(files: dict[str, str]) -> SetupScan:
    return setup_files(DictTree(COMMIT, files))


def blocking(found: SetupScan) -> list[tuple[ScanIssue, str, str | None]]:
    return sorted((w.kind, w.path, w.key) for w in found.warnings if w.blocking)


def pkg(scripts: dict[str, str] | None = None, **keys: object) -> str:
    return json.dumps({"name": "app", "scripts": scripts or {}, **keys})


def files_of(found: SetupScan) -> set[str]:
    return set(found.files)


# ---------------------------------------------------------------- mocha configs found by name


MOCHA_TREE = {
    "package.json": pkg({"test": "mocha"}),
    "test/setup.js": "",
    "tools/hooks.js": "",
    "checks/a.check.js": "",
    "checks/b.check.js": "",
    "checks/readme.md": "",
}


@pytest.mark.parametrize(
    ("name", "text"),
    [
        (
            ".mocharc.yml",
            "require: ./test/setup.js\nfile:\n  - ./tools/hooks.js\nspec: checks/*.check.js\n",
        ),
        (
            ".mocharc.yaml",
            "require: [./test/setup.js]\nfile: ./tools/hooks.js\nspec: ['checks/*.check.js']\n",
        ),
        (
            ".mocharc.json",
            '{ // the setup\n "require": "./test/setup.js", /* hooks */ "file": "./tools/hooks.js",'
            ' "spec": "checks/*.check.js" }',
        ),
        (
            ".mocharc.jsonc",
            '{"require": ["./test/setup.js"], "file": ["./tools/hooks.js"],\n'
            '// specs\n"spec": ["checks/*.check.js"]}',
        ),
        (
            ".mocharc.js",
            "module.exports = { require: './test/setup.js', file: ['./tools/hooks.js'],"
            " spec: 'checks/*.check.js', reporter: 'spec' };",
        ),
        (
            ".mocharc.cjs",
            "const setup = ['./test/setup.js'];\n"
            "module.exports = { require: setup, file: './tools/hooks.js',\n"
            "  spec: 'checks/*.check.js' };",
        ),
    ],
)
def test_every_mocha_config_name_is_read(name: str, text: str) -> None:
    found = full({**MOCHA_TREE, name: text})
    assert files_of(found) == {
        "test/setup.js",
        "tools/hooks.js",
        "checks/a.check.js",
        "checks/b.check.js",
    }
    assert blocking(found) == []


def test_package_json_mocha_key_is_read() -> None:
    tree = {
        **MOCHA_TREE,
        "package.json": pkg(
            {"test": "mocha"}, mocha={"require": "test/setup.js", "spec": "checks"}
        ),
    }
    found = full(tree)
    assert files_of(found) == {
        "test/setup.js",
        "checks/a.check.js",
        "checks/b.check.js",
        "checks/readme.md",
    }
    assert blocking(found) == []


@pytest.mark.parametrize(
    "text",
    [
        "r: ./test/setup.js",
        "require: test/setup.js",  # mocha finds a file relative to its directory without ./
        "node-option: ['require=./test/setup.js', 'enable-source-maps']",
        "n: --require=./test/setup.js",
        "node-option: [import=./test/setup.js]",
        "node-option: [loader=./test/setup.js]",
        "node-option: [experimental-loader=./test/setup.js]",
        "ui: ./test/setup.js",
        "u: ./test/setup.js",
        "reporter: ./test/setup.js",
        "R: ./test/setup.js",
        "_: [test/setup.js]",
        "spec: test/setup.js",
    ],
)
def test_every_mocha_option_that_loads_code_is_read(text: str) -> None:
    found = full({**MOCHA_TREE, ".mocharc.yml": text})
    assert (files_of(found), blocking(found)) == ({"test/setup.js"}, [])


@pytest.mark.parametrize(
    "text",
    [
        "require: [ts-node/register, '@babel/register']",
        "reporter: spec\nui: bdd",
        "node-option: [enable-source-maps, 'unhandled-rejections=strict']",
        "ignore: ['checks/*.js']\nextension: [ts]\ntimeout: 5000",
        "extends: [./a.json]",  # yargs ignores an `extends` that is not a string
        "extends: 3",
        "node-option: ['redirect-warnings=./test/setup.js']",  # writes there; loads nothing
    ],
)
def test_mocha_package_names_and_other_options_name_nothing(text: str) -> None:
    found = full({**MOCHA_TREE, ".mocharc.yml": text})
    assert (files_of(found), blocking(found)) == (set(), [])


@pytest.mark.parametrize(
    ("text", "key"),
    [
        ("require: ./gone.js", "require"),
        ("file: [./gone.js]", "file"),
        ("reporter: ./reporters/gone.js", "reporter"),
        ("node-option: [require=./gone.js]", "node-option"),
    ],
)
def test_a_missing_mocha_path_blocks(text: str, key: str) -> None:
    found = full({**MOCHA_TREE, ".mocharc.yml": text})
    assert blocking(found) == [(ScanIssue.MISSING, ".mocharc.yml", key)]


def test_a_spec_that_matches_nothing_does_not_block() -> None:
    # mocha only warns ("Cannot find any files matching pattern") and runs the rest
    found = full({**MOCHA_TREE, ".mocharc.yml": "spec: [missing/*.js, gone.spec.js]"})
    assert (files_of(found), blocking(found)) == (set(), [])


@pytest.mark.parametrize(
    ("text", "key"),
    [
        ("require: {a: 1}", "require"),
        ("spec: [[checks]]", "spec"),
        ("spec: 'checks/@(a|b).check.js'", "spec"),  # an extglob the scan cannot match
        ("file: 3", "file"),
        ("require: !!binary Li9oaWRkZW4vbG9hZC5qcw==", "require"),  # ./hidden/load.js
        ("require: 2020-01-01", "require"),
        ("file: !!set {./test/setup.js}", "file"),
    ],
)
def test_a_mocha_value_the_scan_cannot_read_blocks(text: str, key: str) -> None:
    found = full({**MOCHA_TREE, ".mocharc.yml": text})
    assert blocking(found) == [(ScanIssue.UNREAD_VALUE, ".mocharc.yml", key)]


@pytest.mark.parametrize(
    "text",
    [
        "require: [\n",  # does not parse
        "require: a\n---\nrequire: b\n",  # two documents: mocha's loader refuses them
        "require: !!python/object:os.system x\n",  # not a safe tag
        "- a\n- b\n",  # not a mapping
    ],
)
def test_a_mocha_yaml_config_that_cannot_be_read_blocks(text: str) -> None:
    found = full({**MOCHA_TREE, ".mocharc.yml": text})
    assert [kind for kind, _, _ in blocking(found)] == [ScanIssue.UNREADABLE]


def test_a_yaml_alias_bomb_is_read_in_bounded_time() -> None:
    bomb = "a: &a [x, x, x, x, x, x, x, x, x]\n"
    for level in "bcdefghij":
        prev = chr(ord(level) - 1)
        bomb += f"{level}: &{level} [*{prev}, *{prev}, *{prev}, *{prev}, *{prev}, *{prev}]\n"
    bomb += "require: *j\n"
    start = time.monotonic()
    found = full({**MOCHA_TREE, ".mocharc.yml": bomb})
    assert time.monotonic() - start < 5
    assert blocking(found) == [(ScanIssue.UNREAD_VALUE, ".mocharc.yml", "require")]


def test_a_self_referencing_yaml_value_blocks() -> None:
    found = full({**MOCHA_TREE, ".mocharc.yml": "require: &r [*r]\n"})
    assert blocking(found) == [(ScanIssue.UNREAD_VALUE, ".mocharc.yml", "require")]


def test_a_json_comment_marker_inside_a_string_is_kept() -> None:
    text = '{"require": "./test/setup.js", "spec": "checks//*.check.js", "x": "/* no */"}'
    found = full({**MOCHA_TREE, "checks/sub/c.check.js": "", ".mocharc.json": text})
    assert "test/setup.js" in files_of(found)
    assert blocking(found) == []


def test_invalid_mocha_json_blocks() -> None:
    found = full({**MOCHA_TREE, ".mocharc.json": '{"require": "./test/setup.js",'})
    assert blocking(found) == [(ScanIssue.UNREADABLE, ".mocharc.json", None)]


def test_a_mocha_js_config_reporter_named_spec_is_not_a_mention() -> None:
    text = "module.exports = { reporter: 'spec', ui: 'bdd', require: ['ts-node/register'] };"
    found = full({**MOCHA_TREE, ".mocharc.js": text})
    assert (files_of(found), blocking(found)) == (set(), [])


def test_a_mocha_js_config_built_from_a_spread_blocks() -> None:
    text = "const base = require('./base');\nmodule.exports = { require: [...base.require] };"
    found = full({**MOCHA_TREE, ".mocharc.js": text, "base.js": "module.exports = {}"})
    assert ScanIssue.UNREAD_MENTION in [kind for kind, _, _ in blocking(found)]


def test_a_mocha_js_config_does_not_read_jest_keys() -> None:
    text = "module.exports = { setupFiles: ['./gone.js'], preset: './gone', rootDir: 'x' };"
    found = full({**MOCHA_TREE, ".mocharc.js": text})
    assert (files_of(found), blocking(found)) == (set(), [])


def test_mocha_paths_resolve_from_every_package_below_a_shared_config() -> None:
    # mocha finds a root .mocharc from each package and resolves `./setup.js` there
    tree = {
        ".mocharc.yml": "require: ./setup.js\nspec: test/*.js",
        "package.json": pkg(),
        "packages/a/package.json": pkg({"test": "mocha"}),
        "packages/a/setup.js": "",
        "packages/a/test/x.js": "",
        "packages/b/package.json": pkg({"test": "mocha"}),
    }
    found = full(tree)
    assert files_of(found) == {"packages/a/setup.js", "packages/a/test/x.js"}
    assert blocking(found) == []


def test_mocha_configs_carry_their_runner_and_are_never_waived() -> None:
    tree = DictTree(COMMIT, {**MOCHA_TREE, ".mocharc.yml": "require: ./gone.js"})
    found = setup_files(tree)
    assert [w.runner for w in found.warnings if w.blocking] == ["mocha"]
    document = {"configs": [{"rootDir": "/workspace"}], "globalConfig": {}, "version": "29.7.0"}
    resolved = parse_jest_show_config(
        json.dumps(document), frozenset(), command="npm test", exit_code=0
    )
    build = build_classifier(tree, resolved=resolved, test_cmd="npm test")
    assert [w.key for w in build.blocking] == ["require"]


def test_a_mocha_config_in_a_fixture_directory_does_not_block() -> None:
    found = full({**MOCHA_TREE, "test/fixtures/proj/.mocharc.yml": "require: ./gone.js"})
    assert blocking(found) == []


# ---------------------------------------------------------------- mocha extends


def test_mocha_extends_a_json_path_from_the_run_directory() -> None:
    tree = {
        **MOCHA_TREE,
        "conf/.mocharc.json": '{"extends": "./shared/base.json"}',
        "shared/base.json": '{"require": "./test/setup.js", "extends": "./more.json"}',
        "shared/more.json": '{"file": "./tools/hooks.js"}',
        "package.json": pkg({"test": "mocha --config conf/.mocharc.json"}),
    }
    found = full(tree)
    assert files_of(found) == {"test/setup.js", "tools/hooks.js"}
    assert {"shared/base.json", "shared/more.json"} <= set(found.configs)
    assert blocking(found) == []


@pytest.mark.parametrize(
    "extends",
    ["mocha-shared-config", "./base.yml", "./base.config.js"],
)
def test_mocha_extends_that_is_not_a_json_path_names_nothing(extends: str) -> None:
    # yargs requires it as a package; anything else fails quietly and is ignored
    tree = {**MOCHA_TREE, ".mocharc.yml": f"extends: {extends}", "base.yml": "require: ./gone.js"}
    found = full(tree)
    assert (files_of(found), blocking(found), set(found.configs)) == (set(), [], set())


def test_mocha_extends_a_missing_json_path_blocks() -> None:
    found = full({**MOCHA_TREE, ".mocharc.yml": "extends: ./gone.json"})
    assert blocking(found) == [(ScanIssue.MISSING, ".mocharc.yml", "extends")]


def test_mocha_extends_an_unreadable_json_file_blocks() -> None:
    tree = {**MOCHA_TREE, ".mocharc.yml": "extends: ./base.json", "base.json": "require: x"}
    found = full(tree)
    assert blocking(found) == [(ScanIssue.UNREADABLE, "base.json", None)]


def test_a_package_json_mocha_extends_is_followed() -> None:
    tree = {
        **MOCHA_TREE,
        "package.json": pkg({"test": "mocha"}, mocha={"extends": "./mocha.base.json"}),
        "mocha.base.json": '{"require": "./test/setup.js"}',
    }
    found = full(tree)
    assert (files_of(found), blocking(found)) == ({"test/setup.js"}, [])


# ---------------------------------------------------------------- mocha in scripts


def test_a_mocha_config_named_by_a_script_resolves_from_the_package_directory() -> None:
    tree = {
        **MOCHA_TREE,
        "package.json": pkg({"test": "mocha --config conf/ci.yml"}),
        "conf/ci.yml": "require: ./test/setup.js\nspec: checks/*.check.js",
    }
    found = full(tree)
    assert files_of(found) == {"test/setup.js", "checks/a.check.js", "checks/b.check.js"}
    assert "conf/ci.yml" in found.configs
    assert blocking(found) == []


def test_a_package_file_named_by_a_script_is_read_for_its_mocha_key() -> None:
    tree = {
        **MOCHA_TREE,
        "package.json": pkg({"test": "mocha --package ./ci/mocha-package.json"}),
        "ci/mocha-package.json": json.dumps({"mocha": {"require": "./test/setup.js"}}),
    }
    found = full(tree)
    assert (files_of(found), blocking(found)) == ({"test/setup.js"}, [])


@pytest.mark.parametrize(
    "script",
    [
        "mocha -r ./test/setup.js",
        "mocha --require=./test/setup.js",
        "mocha --file ./test/setup.js",
        "mocha --reporter ./test/setup.js",
        "mocha -R ./test/setup.js",
        "mocha --ui ./test/setup.js",
        "mocha -n require=./test/setup.js",
        "mocha --node-option=import=./test/setup.js",
        "mocha --spec test/setup.js",
        "mocha test/setup.js",
        "mocha --timeout 5000 --grep fast test/*.js",
        "nyc mocha --recursive -r ts-node/register 'test/**/*.js'",
    ],
)
def test_mocha_command_line_options_are_read(script: str) -> None:
    found = full({**MOCHA_TREE, "package.json": pkg({"test": script})})
    assert (files_of(found), blocking(found)) == ({"test/setup.js"}, [])


def test_mocha_positional_specs_are_globbed_and_never_block() -> None:
    found = full(
        {**MOCHA_TREE, "package.json": pkg({"test": "mocha 'checks/**/*.check.js' gone/*.js"})}
    )
    assert (files_of(found), blocking(found)) == ({"checks/a.check.js", "checks/b.check.js"}, [])


def test_a_missing_mocha_command_line_require_blocks() -> None:
    found = full({**MOCHA_TREE, "package.json": pkg({"test": "mocha -r ./gone.js"})})
    assert blocking(found) == [(ScanIssue.MISSING, "package.json", "--require")]


def test_jest_update_snapshot_flag_through_npm_does_not_block() -> None:
    # `-u` is mocha's --ui too, but far more often jest's --updateSnapshot: it is not read
    tree = {"package.json": pkg({"test": "node scripts/test.js", "snap": "npm test -- -u"})}
    assert blocking(full(tree)) == []


# ---------------------------------------------------------------- jest environment docblock


DOC = "/**\n * @jest-environment {}\n */\ntest('a', () => {{}});\n"


@pytest.mark.parametrize(
    ("test_file", "value", "env"),
    [
        ("src/a.test.js", "./envs/custom.js", "envs/custom.js"),
        ("src/deep/a.test.ts", "<rootDir>/envs/custom.js", "envs/custom.js"),
        ("packages/web/src/a.test.js", "./envs/web.js", "packages/web/envs/web.js"),
        ("src/__tests__/b.js", "./envs/custom", "envs/custom.js"),
    ],
)
def test_a_jest_environment_docblock_path_is_read_from_the_project_root(
    test_file: str, value: str, env: str
) -> None:
    tree = {
        "package.json": pkg({"test": "jest"}),
        "envs/custom.js": "",
        "packages/web/envs/web.js": "",
        test_file: DOC.format(value),
    }
    found = full(tree)
    assert (env in files_of(found), blocking(found)) == (True, [])


@pytest.mark.parametrize(
    "source",
    [
        DOC.format("jsdom"),
        DOC.format("jest-environment-jsdom"),
        "test('a', () => {});\n/** @jest-environment ./gone.js */\n",  # not the opening block
        "// @jest-environment ./gone.js\ntest('a', () => {});\n",  # a line comment
        "/** @vitest-environment ./gone.js */\n",  # vitest takes only a name
        '/**\n * @jest-environment-options {"url": "./gone.js"}\n */\n',
        "/**\n * @jest-environment-options ./gone.js\n */\n",
    ],
)
def test_a_docblock_naming_no_repo_file_is_silent(source: str) -> None:
    found = full({"package.json": pkg({"test": "jest"}), "src/a.test.js": source})
    assert (files_of(found), blocking(found)) == (set(), [])


def test_a_docblock_naming_a_missing_path_blocks() -> None:
    found = full({"package.json": pkg(), "src/a.test.js": DOC.format("./envs/gone.js")})
    assert blocking(found) == [(ScanIssue.MISSING, "src/a.test.js", "@jest-environment")]


def test_a_docblock_in_a_file_that_is_not_a_test_file_is_not_read() -> None:
    found = full({"package.json": pkg(), "src/util.js": DOC.format("./envs/gone.js")})
    assert blocking(found) == []


def test_a_docblock_in_a_fixture_does_not_block() -> None:
    found = full({"package.json": pkg(), "test/fixtures/a.test.js": DOC.format("./gone.js")})
    assert blocking(found) == []


def test_a_docblock_found_after_leading_white_space_with_a_single_star() -> None:
    source = "\n\n  /*\n * @jest-environment ./envs/custom.js\n */\n"
    found = full({"package.json": pkg(), "envs/custom.js": "", "a.spec.mjs": source})
    assert files_of(found) == {"envs/custom.js"}


def test_an_unreadable_test_file_is_not_a_finding() -> None:
    # binary or too large: it is a test file already, and jest reads no docblock from it
    class Unreadable(DictTree):
        def read_text(self, rel_path: str) -> str | None:
            return None if rel_path == "src/a.test.js" else super().read_text(rel_path)

    found = setup_files(Unreadable(COMMIT, {"package.json": pkg(), "src/a.test.js": "x"}))
    assert blocking(found) == []


# ---------------------------------------------------------------- jest coverage reporters


def test_coverage_reporters_built_from_dirname_are_read() -> None:
    config = (
        "const path = require('path');\n"
        "module.exports = { coverageReporters: ['text', [path.join(__dirname, 'tools/cov.js'), {}],"
        " path.resolve(__dirname, 'tools/cov2.js')] };"
    )
    found = full({"jest.config.js": config, "tools/cov.js": "", "tools/cov2.js": ""})
    assert (files_of(found), blocking(found)) == ({"tools/cov.js", "tools/cov2.js"}, [])


def test_coverage_reporters_as_names_are_read_when_the_file_exists_and_never_block() -> None:
    # jest fails to load `./x` and `<rootDir>/x` without failing the run: never missing
    reporters = ["lcov", ["./tools/cov.js", {}], "<rootDir>/tools/gone.js", ["./gone.js", {"a": 1}]]
    found = full({"package.json": pkg(jest={"coverageReporters": reporters}), "tools/cov.js": ""})
    assert (files_of(found), blocking(found)) == ({"tools/cov.js"}, [])


@pytest.mark.parametrize("reporters", [[[{"x": 1}, {}]], [3], [[]]])
def test_a_coverage_reporter_the_scan_cannot_read_blocks(reporters: object) -> None:
    found = full({"package.json": pkg(jest={"coverageReporters": reporters})})
    assert blocking(found) == [(ScanIssue.UNREAD_VALUE, "package.json", "coverageReporters")]


def test_a_computed_coverage_reporter_in_code_blocks_and_is_never_waived() -> None:
    config = "module.exports = { coverageReporters: [process.env.REPORTER] };"
    tree = DictTree(COMMIT, {"jest.config.js": config})
    found = setup_files(tree)
    assert blocking(found) == [(ScanIssue.UNREAD_VALUE, "jest.config.js", "coverageReporters")]
    document = {"configs": [{"rootDir": "/workspace"}], "globalConfig": {}, "version": "29.7.0"}
    resolved = parse_jest_show_config(
        json.dumps(document), frozenset(), command="npm test", exit_code=0
    )
    build = build_classifier(tree, resolved=resolved, test_cmd="npm test")
    assert [w.key for w in build.blocking] == ["coverageReporters"]


# ---------------------------------------------------------------- edges and caps


def test_mocha_spec_arguments_after_a_double_dash_are_specs() -> None:
    found = full({**MOCHA_TREE, "package.json": pkg({"test": "mocha --bail -- test/setup.js"})})
    assert files_of(found) == {"test/setup.js"}


def test_a_mocha_spec_outside_the_tree_names_nothing() -> None:
    found = full({**MOCHA_TREE, ".mocharc.yml": "spec: ../elsewhere/*.js"})
    assert (files_of(found), blocking(found)) == (set(), [])


def test_a_mocha_file_without_a_dot_is_a_path_from_the_run_directory() -> None:
    found = full({**MOCHA_TREE, ".mocharc.yml": "file: tools/hooks.js"})
    assert files_of(found) == {"tools/hooks.js"}
    gone = full({**MOCHA_TREE, ".mocharc.yml": "file: tools/gone.js"})
    assert blocking(gone) == [(ScanIssue.MISSING, ".mocharc.yml", "file")]


def test_an_empty_mocha_yaml_config_names_nothing() -> None:
    found = full({**MOCHA_TREE, ".mocharc.yml": "# nothing yet\n"})
    assert (files_of(found), blocking(found)) == (set(), [])


def test_an_unreadable_mocha_config_blocks() -> None:
    class Unreadable(DictTree):
        def read_text(self, rel_path: str) -> str | None:
            return None if rel_path == ".mocharc.yml" else super().read_text(rel_path)

    found = setup_files(Unreadable(COMMIT, {**MOCHA_TREE, ".mocharc.yml": "x"}))
    assert blocking(found) == [(ScanIssue.UNREADABLE, ".mocharc.yml", None)]


def test_a_mocha_js_config_past_the_value_cap_blocks() -> None:
    names = ", ".join(f"'./s{i}.js'" for i in range(test_scan.MAX_VALUES + 1))
    found = full({**MOCHA_TREE, ".mocharc.js": f"module.exports = {{ require: [{names}] }};"})
    assert blocking(found) == [(ScanIssue.TOO_DEEP, ".mocharc.js", None)]


def test_a_computed_mocha_extends_in_code_blocks() -> None:
    found = full({**MOCHA_TREE, ".mocharc.js": "module.exports = { extends: pick() };"})
    assert blocking(found) == [(ScanIssue.UNREAD_VALUE, ".mocharc.js", "extends")]


def test_mocha_extends_in_a_loop_is_read_once() -> None:
    tree = {
        **MOCHA_TREE,
        ".mocharc.json": '{"extends": "./a.json"}',
        "a.json": '{"extends": "./b.json", "require": "./test/setup.js"}',
        "b.json": '{"extends": "./a.json"}',
    }
    found = full(tree)
    assert (files_of(found), blocking(found)) == ({"test/setup.js"}, [])
    assert set(found.configs) == {"a.json", "b.json"}


def test_mocha_configs_past_the_cap_block(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(test_scan, "MAX_CONFIG_FILES", 1)
    found = full({"a/.mocharc.yml": "", "b/.mocharc.yml": ""})
    assert (ScanIssue.TOO_MANY, "", None) in blocking(found)


def test_test_files_past_the_docblock_cap_block(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(test_scan, "MAX_TEST_FILES", 1)
    found = full({"a.test.js": "", "b.test.js": DOC.format("./gone.js")})
    assert blocking(found) == [(ScanIssue.TOO_MANY, "", None)]


def test_coverage_reporters_from_a_constant_and_with_comments_are_read() -> None:
    config = (
        "const path = require('path');\n"
        "const REPORTERS = [path.join(__dirname, 'tools/cov.js')];\n"
        "module.exports = { coverageReporters: REPORTERS, projects: [{ coverageReporters: [\n"
        "  // the html one\n  [path.join(__dirname, 'tools/cov2.js'), /* opts */ {}], [],\n] }] };"
    )
    found = full({"jest.config.js": config, "tools/cov.js": "", "tools/cov2.js": ""})
    assert files_of(found) == {"tools/cov.js", "tools/cov2.js"}
    assert blocking(found) == [(ScanIssue.UNREAD_VALUE, "jest.config.js", "coverageReporters")]


def test_mocha_extends_reads_its_base_as_strict_json() -> None:
    # yargs parses an `extends` file with JSON.parse: comments make it unreadable
    tree = {**MOCHA_TREE, ".mocharc.yml": "extends: ./base.json", "base.json": "{} // no"}
    assert blocking(full(tree)) == [(ScanIssue.UNREADABLE, "base.json", None)]


def test_an_escaped_quote_does_not_end_a_json_string() -> None:
    text = '{"x": "a \\" // not a comment", "require": "./test/setup.js"}'
    found = full({**MOCHA_TREE, ".mocharc.json": text})
    assert (files_of(found), blocking(found)) == ({"test/setup.js"}, [])


def test_a_mocha_spec_never_names_installed_packages() -> None:
    tree = {**MOCHA_TREE, "node_modules/x/a.spec.js": "", "src/b.spec.js": ""}
    found = full({**tree, ".mocharc.yml": "spec: '**/*.spec.js'"})
    assert files_of(found) == {"src/b.spec.js"}


def test_a_bare_mocha_extends_json_name_is_a_path_from_the_run_directory() -> None:
    # yargs resolves `gone.json` from the run directory: missing, mocha fails (ENOENT)
    found = full({**MOCHA_TREE, ".mocharc.yml": "extends: gone.json"})
    assert blocking(found) == [(ScanIssue.MISSING, ".mocharc.yml", "extends")]


def test_the_value_of_a_mocha_option_is_not_a_spec() -> None:
    found = full(
        {**MOCHA_TREE, "package.json": pkg({"test": "mocha --grep tools/hooks.js test/setup.js"})}
    )
    assert files_of(found) == {"test/setup.js"}


def test_a_mocha_js_config_follows_the_modules_it_spreads_in() -> None:
    tree = {
        **MOCHA_TREE,
        ".mocharc.js": "module.exports = { ...require('./mocha.base.js'), spec: 'gone/*.js' };",
        "mocha.base.js": "const s = require('./mocha.shared');\nmodule.exports = { ...s };",
        "mocha.shared.js": "module.exports = { require: ['./test/setup.js'] };",
    }
    found = full(tree)
    assert files_of(found) == {"test/setup.js"}
    assert {"mocha.base.js", "mocha.shared.js"} <= set(found.configs)
    assert blocking(found) == []


def test_a_mocha_import_chain_past_the_hop_limit_blocks() -> None:
    tree = {
        **MOCHA_TREE,
        ".mocharc.js": "module.exports = require('./a.js');",
        "a.js": "module.exports = require('./b.js');",
        "b.js": "module.exports = require('./c.js');",
        "c.js": "module.exports = { require: './test/setup.js' };",
    }
    found = full(tree)
    assert (files_of(found), blocking(found)) == (set(), [(ScanIssue.TOO_FAR, "b.js", None)])


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            "module.exports = require(process.env.MOCHA_BASE);",
            [(ScanIssue.UNREAD_VALUE, ".mocharc.js", "import")],
        ),
        (
            "module.exports = require(path.resolve('tools/hooks.js'));",
            [(ScanIssue.UNREAD_VALUE, ".mocharc.js", "import")],
        ),
        ("module.exports = { ...require('mocha-shared-config') };", []),
        ("module.exports = require('./gone.js');", [(ScanIssue.MISSING, ".mocharc.js", "import")]),
    ],
)
def test_a_mocha_js_import_the_scan_cannot_follow(text: str, expected: list[object]) -> None:
    found = full({**MOCHA_TREE, ".mocharc.js": "const path = require('path');\n" + text})
    assert blocking(found) == expected


def test_a_module_two_mocha_configs_share_is_read_for_each_one() -> None:
    # `./setup.js` resolves from each config's own run directory
    tree = {
        "a/.mocharc.js": "module.exports = require('../shared/mocha.js');",
        "b/.mocharc.js": "module.exports = require('../shared/mocha.js');",
        "shared/mocha.js": "module.exports = { require: './setup.js' };",
        "a/setup.js": "",
        "b/setup.js": "",
    }
    found = full(tree)
    assert (files_of(found), blocking(found)) == ({"a/setup.js", "b/setup.js"}, [])


def test_a_module_imported_twice_is_read_once() -> None:
    text = "module.exports = { ...require('./a.js'), ...require('./a.js') };"
    found = full(
        {
            **MOCHA_TREE,
            ".mocharc.js": text,
            "a.js": "module.exports = { file: './tools/hooks.js' };",
        }
    )
    assert (files_of(found), blocking(found)) == ({"tools/hooks.js"}, [])


# ---------------------------------------------------------------- spec review (P2-15e)


@pytest.mark.parametrize(
    "text",
    [
        "import: ./test/setup.js",
        "loader: ./test/setup.js",
        "experimental-loader: ./test/setup.js",
        "require: ./tools/hooks.js,./test/setup.js",  # mocha splits list options on commas
        "file: [' ./test/setup.js , ./tools/hooks.js']",
    ],
)
def test_node_flags_and_comma_lists_in_a_mocha_config_are_read(text: str) -> None:
    found = full({**MOCHA_TREE, ".mocharc.yml": text})
    assert "test/setup.js" in files_of(found)
    assert blocking(found) == []


@pytest.mark.parametrize(
    "script",
    [
        "mocha --import=./test/setup.js checks/x.js",
        "mocha --import ./test/setup.js",
        "mocha --loader=./test/setup.js",
        "mocha --experimental-loader ./test/setup.js",
        "mocha -r ts-node/register,./test/setup.js",
        "nyc _mocha --require ./test/setup.js",
        "node_modules/.bin/_mocha test/setup.js",
        "mocha test/setup",  # mocha tries the spec's extensions when the path is missing
    ],
)
def test_more_mocha_command_lines_are_read(script: str) -> None:
    found = full({**MOCHA_TREE, "package.json": pkg({"test": script})})
    assert (files_of(found), blocking(found)) == ({"test/setup.js"}, [])


def test_underscore_mocha_reads_its_named_config() -> None:
    tree = {
        **MOCHA_TREE,
        "package.json": pkg({"test": "_mocha --config conf/mocha.yml"}),
        "conf/mocha.yml": "require: ./test/setup.js",
    }
    assert files_of(full(tree)) == {"test/setup.js"}


def test_a_spec_glob_with_a_brace_list_is_not_split_on_its_comma() -> None:
    found = full({**MOCHA_TREE, ".mocharc.yml": "spec: checks/{a,b}.check.js"})
    assert files_of(found) == {"checks/a.check.js", "checks/b.check.js"}


def test_a_spec_without_an_extension_in_a_config_is_matched() -> None:
    found = full({**MOCHA_TREE, ".mocharc.yml": "spec: checks/a.check"})
    assert files_of(found) == {"checks/a.check.js"}


def test_a_missing_mocha_import_flag_blocks() -> None:
    found = full({**MOCHA_TREE, ".mocharc.yml": "import: ./gone.mjs"})
    assert blocking(found) == [(ScanIssue.MISSING, ".mocharc.yml", "import")]


@pytest.mark.parametrize(
    "text",
    [
        "module.exports = { spec: [path.join(__dirname, 'checks/*.check.js')] };",
        "module.exports = { spec: path.resolve(__dirname, 'checks') };",
    ],
)
def test_a_mocha_js_spec_built_from_dirname_is_globbed(text: str) -> None:
    tree = {**MOCHA_TREE, ".mocharc.js": "const path = require('path');\n" + text}
    found = full(tree)
    assert {"checks/a.check.js", "checks/b.check.js"} <= files_of(found)
    assert blocking(found) == []


@pytest.mark.parametrize(
    "scripts",
    [
        {"test": "mocha", "smoke": "npm test -- test/setup.js"},
        {"test": "mocha", "smoke": "yarn test test/setup.js"},
        {"test": "mocha", "both": 'concurrently "npm test -- test/setup.js" "tsc -w"'},
        {"unit": "nyc mocha --recursive", "smoke": "pnpm run unit test/setup.js"},
    ],
)
def test_spec_arguments_passed_to_a_mocha_script_are_read(scripts: dict[str, str]) -> None:
    found = full({**MOCHA_TREE, "package.json": pkg(scripts)})
    assert (files_of(found), blocking(found)) == ({"test/setup.js"}, [])


def test_spec_arguments_passed_to_a_mocha_script_that_moves_block() -> None:
    scripts = {"e2e": "cd e2e && mocha", "smoke": "npm run e2e -- test/setup.js"}
    found = full({**MOCHA_TREE, "package.json": pkg(scripts)})
    assert [kind for kind, _, _ in blocking(found)] == [ScanIssue.UNREAD_VALUE]


@pytest.mark.parametrize(
    "scripts",
    [
        {"both": "jest && mocha", "smoke": "npm run both -- test/setup.js"},
        {"test": "mocha", "b": "echo 'open", "smoke": "npm run b -- test/setup.js"},  # unreadable
    ],
)
def test_spec_arguments_passed_to_a_script_that_cannot_be_told_block(
    scripts: dict[str, str],
) -> None:
    found = full({**MOCHA_TREE, "package.json": pkg(scripts)})
    assert [kind for kind, _, _ in blocking(found)] == [ScanIssue.UNREAD_VALUE]


def test_an_option_value_passed_to_a_mocha_script_is_not_a_spec() -> None:
    # npm drops the first `--`; `test` is `--grep`'s value, not the test directory
    scripts = {"test": "mocha", "g": "npm test -- --grep test"}
    found = full({**MOCHA_TREE, "package.json": pkg(scripts)})
    assert (files_of(found), blocking(found)) == (set(), [])


@pytest.mark.parametrize(
    "scripts",
    [
        {"build": "tsc", "watch": "npm run build -- --watch src"},
        {"test": "node scripts/test.js", "t": "npm test -- src/a.test.js"},
        {"test": "cd server && mocha"},  # no spec or option: the server's own config is read
        {"test": "mocha", "build": "tsc", "watch": "npm run build -- test"},
        {"t": "cd sub && npm test -- test"},  # no script runs mocha: the arguments load nothing
        {"test": "jest", "a": "cd sub && npm test -- test; eslint -c .eslintrc"},
        {"test": "mocha", "a": 'cd sub && concurrently "npm test" "tsc -w"'},  # nothing passed
        {"test": "mocha", "a": "yarn exec npm run b", "b": "echo 'open"},  # b cannot be read
    ],
)
def test_arguments_to_scripts_that_do_not_run_mocha_stay_silent(scripts: dict[str, str]) -> None:
    found = full({**MOCHA_TREE, "package.json": pkg(scripts)})
    assert (files_of(found), blocking(found)) == (set(), [])


@pytest.mark.parametrize(
    "source",
    [
        "﻿/**\n * @jest-environment ./envs/custom.js\n */\n",  # after a byte-order mark
        "/**\n * @jest-environment\n * ./envs/custom.js\n */\n",  # the value on the next line
        "/**\n * @jest-environment ./envs/custom.js // our env\n */\n",  # a trailing comment
    ],
)
def test_jest_docblock_forms_jest_reads(source: str) -> None:
    found = full({"package.json": pkg(), "envs/custom.js": "", "src/a.test.js": source})
    assert (files_of(found), blocking(found)) == ({"envs/custom.js"}, [])


@pytest.mark.parametrize(
    "source",
    [
        "// @vitest-environment myenv\ntest('a', () => {});\n",
        "import { test } from 'vitest';\n/* @jest-environment myenv */\n",  # anywhere in the file
    ],
)
def test_a_vitest_environment_name_can_be_a_file_from_the_root(source: str) -> None:
    # vitest tries `vitest-environment-myenv`, then `<root>/myenv`
    found = full({"package.json": pkg(), "myenv.ts": "", "src/a.test.ts": source})
    assert (files_of(found), blocking(found)) == ({"myenv.ts"}, [])


@pytest.mark.parametrize(
    "source",
    [
        "// @vitest-environment jsdom\n",
        "// @vitest-environment happy-dom\n",
        "// @vitest-environment gone\n",
    ],
)
def test_a_vitest_environment_that_is_builtin_or_a_package_is_silent(source: str) -> None:
    found = full({"package.json": pkg(), "jsdom.js": "", "src/a.test.ts": source})
    assert (files_of(found), blocking(found)) == (set(), [])


@pytest.mark.parametrize(
    ("environment", "files", "block"),
    [
        ("./tools/env.ts", {"tools/env.ts"}, []),
        ("myenv", {"myenv.ts"}, []),
        ("jsdom", set(), []),
        ("./tools/gone.ts", set(), [(ScanIssue.MISSING, "vitest.config.ts", "environment")]),
    ],
)
def test_a_vitest_config_environment_is_read(
    environment: str, files: set[str], block: list[object]
) -> None:
    config = f"export default {{ test: {{ environment: '{environment}' }} }};"
    tree = {"vitest.config.ts": config, "tools/env.ts": "", "myenv.ts": "", "jsdom.ts": ""}
    found = full(tree)
    assert (files_of(found), blocking(found)) == (files, block)


def test_an_environment_key_outside_a_vitest_test_section_is_not_read() -> None:
    config = "export default { define: { environment: './gone.ts' } };"
    assert blocking(full({"vitest.config.ts": config})) == []


def test_a_coverage_reporter_reached_from_istanbul_reports_is_read() -> None:
    # istanbul-reports first requires `<its lib dir>/<name>`: three levels up is the repo
    reporters = ["../../../tools/cov.js", "../index.js"]  # the second is istanbul-reports' own
    tree = {
        "package.json": pkg(jest={"coverageReporters": reporters}),
        "tools/cov.js": "",
        "node_modules/istanbul-reports/index.js": "",
    }
    found = full(tree)
    assert (files_of(found), blocking(found)) == ({"tools/cov.js"}, [])
    assert [w.message for w in found.warnings if "cov.js" in w.message] == []
