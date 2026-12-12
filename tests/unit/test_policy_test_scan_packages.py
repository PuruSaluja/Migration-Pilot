"""P2-15f (SPEC §11.2, D2): packages of this repository named by name.

A workspace install links each repo package into `node_modules`, so a config's bare import, a
`preset` by name, a setup value or a mocha option naming one loads that package's code. The
rules follow what the real tools did (checked with jest 29.7.0, vitest 3.2.7 and mocha 11.8.0
in a workspace whose `node_modules` linked the repo's packages):

- jest followed `require('@org/base')` from a config, `preset: '@org/preset'` as
  `@org/preset/jest-preset.js`, and setup files by name, a subpath through `exports`
  (`@org/setup/extra`); `--showConfig` printed the repo paths;
- jest took the `require` condition of `exports`, vitest the `import` one and mocha
  `require`: which entry runs depends on the tool, so every entry a package offers counts;
- mocha followed `extends: '@org/mrc'` (yargs requires a package by name) and
  `require: '@org/setup'`.

A package's entry that is not in the tree (a build output) cannot be read: it blocks.
"""

from __future__ import annotations

import json

import pytest

from mpilot.policy import test_scan
from mpilot.policy.test_scan import ScanIssue, SetupScan, setup_files
from mpilot.testing.doubles import DictTree

COMMIT = "a" * 40


def full(files: dict[str, str]) -> SetupScan:
    return setup_files(DictTree(COMMIT, files))


def blocking(found: SetupScan) -> list[tuple[ScanIssue, str, str | None]]:
    return sorted((w.kind, w.path, w.key) for w in found.warnings if w.blocking)


def manifest(name: str, **keys: object) -> str:
    return json.dumps({"name": name, **keys})


ROOT = {"package.json": json.dumps({"name": "root", "workspaces": ["packages/*"]})}

SETUP_PACKAGE = {
    "packages/setup/package.json": manifest(
        "@org/setup",
        main="./lib/main.js",
        exports={
            ".": {
                "types": "./lib/index.d.ts",
                "require": "./lib/cjs.js",
                "import": "./lib/esm.mjs",
                "default": "./lib/default.js",
            },
            "./extra": "./lib/extra.js",
            "./tools/*": {"node": "./lib/tools/*.js"},
        },
    ),
    **{
        f"packages/setup/lib/{name}": ""
        for name in ("main.js", "cjs.js", "esm.mjs", "default.js", "extra.js", "index.d.ts")
    },
    "packages/setup/lib/tools/a.js": "",
    "packages/setup/lib/other.js": "",
}
ENTRIES = {
    "packages/setup/lib/main.js",
    "packages/setup/lib/cjs.js",
    "packages/setup/lib/esm.mjs",
    "packages/setup/lib/default.js",
}


# ---------------------------------------------------------------- jest configs importing packages


@pytest.mark.parametrize(
    "config",
    [
        ("jest.config.js", "module.exports = require('@org/base');"),
        ("jest.config.js", "module.exports = { ...require('@org/base'), verbose: true };"),
        ("jest.config.ts", "import base from '@org/base';\nexport default base;"),
        ("jest.config.mjs", "export { default } from '@org/base';"),
    ],
)
def test_a_config_importing_a_repo_package_reads_its_entry(config: tuple[str, str]) -> None:
    name, text = config
    tree = {
        **ROOT,
        "packages/base/package.json": manifest("@org/base"),
        "packages/base/index.js": "module.exports = { setupFiles: ['<rootDir>/test/setup.js'] };",
        "test/setup.js": "",
        name: text,
    }
    found = full(tree)
    assert "packages/base/index.js" in found.configs
    assert "test/setup.js" in found.files
    assert blocking(found) == []
    assert found.workspace_imports == frozenset()


@pytest.mark.parametrize(
    ("spec", "entry"),
    [
        ("@org/base", "packages/base/src/main.js"),  # `main` without an extension
        ("@org/base/presets/web", "packages/base/presets/web.js"),  # a subpath, no `exports`
        ("@org/base/presets", "packages/base/presets/index.js"),  # a directory
        ("base-cfg", "packages/cfg/index.cjs"),  # no `main`: the index file
    ],
)
def test_a_repo_package_entry_is_found_as_node_finds_it(spec: str, entry: str) -> None:
    tree = {
        **ROOT,
        "packages/base/package.json": manifest("@org/base", main="src/main"),
        "packages/base/src/main.js": "",
        "packages/base/presets/web.js": "",
        "packages/base/presets/index.js": "",
        "packages/cfg/package.json": manifest("base-cfg"),
        "packages/cfg/index.cjs": "",
        "jest.config.js": f"module.exports = require('{spec}');",
    }
    found = full(tree)
    assert entry in found.configs
    assert blocking(found) == []


def test_a_preset_by_name_reads_the_packages_jest_preset() -> None:
    tree = {
        **ROOT,
        "packages/preset/package.json": manifest("@org/preset"),
        "packages/preset/jest-preset.js": "module.exports = { setupFiles: ['<rootDir>/s.js'] };",
        "packages/preset/index.js": "module.exports = {};",  # not what jest loads, not read
        "jest.config.js": "module.exports = { preset: '@org/preset' };",
        "s.js": "",
    }
    found = full(tree)
    assert "packages/preset/jest-preset.js" in found.configs
    assert "packages/preset/index.js" not in found.configs
    assert "s.js" in found.files
    assert blocking(found) == []


@pytest.mark.parametrize(
    ("preset", "path"),
    [
        ("@org/configs/web", "packages/configs/web/jest-preset.json"),  # `<name>/jest-preset`
        ("jest-preset-org", "packages/jp/jest-preset.json"),
    ],
)
def test_a_preset_by_name_may_be_json_or_below_the_package(preset: str, path: str) -> None:
    tree = {
        **ROOT,
        "packages/configs/package.json": manifest("@org/configs"),
        "packages/configs/web/jest-preset.json": json.dumps({"setupFiles": ["<rootDir>/s.js"]}),
        "packages/jp/package.json": manifest("jest-preset-org"),
        "packages/jp/jest-preset.json": json.dumps({"setupFiles": ["<rootDir>/s.js"]}),
        "package.json": json.dumps({"name": "root", "jest": {"preset": preset}}),
        "s.js": "",
    }
    found = full(tree)
    assert path in found.configs
    assert "s.js" in found.files
    assert blocking(found) == []


def test_a_repo_package_imported_through_a_computed_name_is_read() -> None:
    tree = {
        **ROOT,
        "packages/base/package.json": manifest("@org/base"),
        "packages/base/index.js": "module.exports = {};",
        "jest.config.js": "const path = require('path');\n"
        "module.exports = require(path.join('@org', 'base'));",
    }
    found = full(tree)
    assert "packages/base/index.js" in found.configs
    assert blocking(found) == []


def test_repo_packages_chained_past_the_hop_limit_block() -> None:
    tree = {
        **ROOT,
        **{f"packages/p{i}/package.json": manifest(f"p{i}") for i in range(4)},
        **{f"packages/p{i}/index.js": f"module.exports = require('p{i + 1}');" for i in range(3)},
        "packages/p3/index.js": "module.exports = {};",
        "jest.config.js": "module.exports = require('p0');",
    }
    found = full(tree)
    assert blocking(found) == [(ScanIssue.TOO_FAR, "packages/p1/index.js", None)]
    assert "packages/p1/index.js" in found.configs
    assert "packages/p2/index.js" not in found.configs


@pytest.mark.parametrize(
    "spec",
    ["ts-jest", "@testing-library/jest-dom", "node:path", "@org/elsewhere", "fixture-pkg"],
)
def test_a_package_that_is_not_this_repos_names_nothing(spec: str) -> None:
    tree = {
        **ROOT,
        "node_modules/ts-jest/package.json": manifest("ts-jest"),  # installed, not the repo's
        "test/fixtures/pkg/package.json": manifest("fixture-pkg"),  # data a test feeds a tool
        "jest.config.js": f"module.exports = require('{spec}');",
    }
    found = full(tree)
    assert (found.configs, found.warnings) == (frozenset(), ())


def test_two_repo_packages_with_one_name_both_count() -> None:
    tree = {
        **ROOT,
        "packages/a/package.json": manifest("@org/base"),
        "packages/a/index.js": "module.exports = {};",
        "examples/a/package.json": manifest("@org/base"),
        "examples/a/index.js": "module.exports = {};",
        "jest.config.js": "module.exports = require('@org/base');",
    }
    assert {"packages/a/index.js", "examples/a/index.js"} <= full(tree).configs


@pytest.mark.parametrize(
    "package",
    [
        manifest("@org/base", main="dist/index.js"),  # a build output, not in the tree
        manifest("@org/base", exports="./dist/index.js"),
        manifest("@org/base"),  # no `main` and no index file
        manifest("@org/base", main="node_modules/dep/index.js"),  # installed code, not the repo's
        manifest("@org/base", main="../../../outside.js"),  # outside the tree
    ],
)
def test_a_repo_package_whose_entry_is_not_in_the_tree_blocks(package: str) -> None:
    tree = {
        **ROOT,
        "packages/base/package.json": package,
        "packages/base/src/index.ts": "export default {};",
        "packages/base/node_modules/dep/index.js": "",
        "jest.config.js": "module.exports = require('@org/base');",
    }
    found = full(tree)
    assert blocking(found) == [(ScanIssue.WORKSPACE_IMPORT, "jest.config.js", "import")]
    assert found.workspace_imports == frozenset({"jest.config.js"})


def test_a_preset_by_name_with_no_jest_preset_in_the_tree_blocks() -> None:
    tree = {
        **ROOT,
        "packages/preset/package.json": manifest("@org/preset"),
        "packages/preset/index.js": "",
        "jest.config.js": "module.exports = { preset: '@org/preset' };",
    }
    assert blocking(full(tree)) == [(ScanIssue.WORKSPACE_IMPORT, "jest.config.js", "preset")]


# ---------------------------------------------------------------- setup values naming packages


def test_a_setup_file_by_name_counts_every_entry_the_package_offers() -> None:
    tree = {
        **ROOT,
        **SETUP_PACKAGE,
        "jest.config.js": "module.exports = { setupFiles: ['@org/setup'] };",
    }
    found = full(tree)
    assert found.files == ENTRIES
    assert blocking(found) == []


@pytest.mark.parametrize(
    ("spec", "files"),
    [
        ("@org/setup/extra", {"packages/setup/lib/extra.js"}),  # an `exports` subpath
        ("@org/setup/tools/a", {"packages/setup/lib/tools/a.js"}),  # a pattern
        ("@org/setup/lib/other.js", {"packages/setup/lib/other.js"}),  # not exported: a path
    ],
)
def test_a_setup_file_below_a_package_is_found(spec: str, files: set[str]) -> None:
    tree = {
        **ROOT,
        **SETUP_PACKAGE,
        "vitest.config.ts": f"export default {{ test: {{ setupFiles: ['{spec}'] }} }};",
    }
    found = full(tree)
    assert (found.files, blocking(found)) == (files, [])


def test_a_setup_file_by_name_also_counts_a_file_of_that_name() -> None:
    # every match counts: the scan does not decide between them
    tree = {
        **ROOT,
        **SETUP_PACKAGE,
        "@org/setup.js": "",
        "jest.config.js": "module.exports = { setupFilesAfterEnv: ['@org/setup'] };",
    }
    assert full(tree).files == ENTRIES | {"@org/setup.js"}


@pytest.mark.parametrize(
    ("config", "name"),
    [
        ("module.exports = { testEnvironment: 'custom' };", "jest-environment-custom"),
        ("module.exports = { testEnvironment: 'custom' };", "custom"),
        ("module.exports = { globalSetup: 'custom' };", "custom"),
        ("module.exports = { testSequencer: 'custom' };", "jest-sequencer-custom"),
    ],
)
def test_jest_tries_its_environment_prefix_on_a_package_name(config: str, name: str) -> None:
    tree = {
        **ROOT,
        "packages/env/package.json": manifest(name),
        "packages/env/index.js": "",
        "jest.config.js": config,
    }
    assert full(tree).files == {"packages/env/index.js"}


def test_a_setup_value_naming_a_package_with_no_entry_in_the_tree_blocks() -> None:
    tree = {
        **ROOT,
        "packages/setup/package.json": manifest("@org/setup", main="dist/index.js"),
        "jest.config.js": "module.exports = { setupFiles: ['@org/setup'] };",
    }
    found = full(tree)
    assert blocking(found) == [(ScanIssue.WORKSPACE_IMPORT, "jest.config.js", "setupFiles")]


def test_a_jest_runner_named_on_the_command_line_tries_its_prefix() -> None:
    tree = {
        "packages/r/package.json": manifest("jest-runner-custom"),
        "packages/r/index.js": "",
        "package.json": json.dumps({"name": "root", "scripts": {"test": "jest --runner custom"}}),
    }
    assert full(tree).files == {"packages/r/index.js"}


def test_a_vitest_environment_package_with_no_entry_in_the_tree_blocks() -> None:
    tree = {
        **ROOT,
        "packages/env/package.json": manifest("vitest-environment-custom", main="dist/i.js"),
        "src/a.test.ts": "// @vitest-environment custom\n",
    }
    assert blocking(full(tree)) == [
        (ScanIssue.WORKSPACE_IMPORT, "src/a.test.ts", "@vitest-environment")
    ]


def test_a_script_option_naming_a_repo_package_is_read() -> None:
    tree = {
        **SETUP_PACKAGE,
        "package.json": json.dumps(
            {"name": "root", "scripts": {"test": "jest --setupFiles @org/setup"}}
        ),
    }
    assert full(tree).files == ENTRIES


@pytest.mark.parametrize(
    "source",
    [
        "/**\n * @jest-environment custom\n */\n",
        "// @vitest-environment custom\n",
    ],
)
def test_an_environment_docblock_naming_a_repo_package_is_read(source: str) -> None:
    prefix = "jest" if "jest" in source else "vitest"
    tree = {
        **ROOT,
        "packages/env/package.json": manifest(f"{prefix}-environment-custom"),
        "packages/env/index.js": "",
        "src/a.test.js": source,
    }
    found = full(tree)
    assert (found.files, blocking(found)) == ({"packages/env/index.js"}, [])


def test_a_vitest_environment_counts_the_package_and_the_root_file() -> None:
    tree = {
        **ROOT,
        "packages/env/package.json": manifest("vitest-environment-custom"),
        "packages/env/index.js": "",
        "custom.ts": "",
        "vitest.config.ts": "export default { test: { environment: 'custom' } };",
    }
    assert full(tree).files == {"packages/env/index.js", "custom.ts"}


# ---------------------------------------------------------------- vitest configs


def test_a_vitest_config_importing_a_repo_package_reads_it() -> None:
    tree = {
        **ROOT,
        "packages/vite-base/package.json": manifest(
            "@org/vite-base", exports={".": {"import": "./src/index.ts"}}
        ),
        "packages/vite-base/src/index.ts": "export default { test: { setupFiles: ['./s.ts'] } };",
        "packages/vite-base/src/s.ts": "",
        "vitest.config.ts": "import base from '@org/vite-base';\nexport default base;",
    }
    found = full(tree)
    assert "packages/vite-base/src/index.ts" in found.configs
    assert blocking(found) == []


# ---------------------------------------------------------------- mocha


MOCHA = {
    **ROOT,
    **SETUP_PACKAGE,
    "packages/mrc/package.json": manifest("@org/mrc", main="rc.js"),
    "packages/mrc/rc.js": "module.exports = { require: ['./test/hooks.js'] };",
    "test/hooks.js": "",
}


@pytest.mark.parametrize(
    "text",
    [
        "require: '@org/setup'",
        "file: []\nrequire: [ts-node/register, '@org/setup']",
    ],
)
def test_a_mocha_option_naming_a_repo_package_is_read(text: str) -> None:
    found = full({**MOCHA, ".mocharc.yml": text})
    assert (found.files, blocking(found)) == (ENTRIES, [])


@pytest.mark.parametrize(
    "rc",
    [
        (".mocharc.yml", "extends: '@org/mrc'"),
        (".mocharc.js", "module.exports = { ...require('@org/mrc') };"),
    ],
)
def test_a_mocha_config_from_a_repo_package_is_read(rc: tuple[str, str]) -> None:
    name, text = rc
    found = full({**MOCHA, name: text})
    assert "packages/mrc/rc.js" in found.configs
    assert "test/hooks.js" in found.files  # resolved from where mocha runs
    assert blocking(found) == []


def test_a_mocha_script_requiring_a_repo_package_is_read() -> None:
    tree = {**MOCHA, "package.json": json.dumps({"scripts": {"test": "mocha -r @org/setup"}})}
    assert full(tree).files == ENTRIES


def test_a_mocha_config_from_a_repo_package_with_no_entry_in_the_tree_blocks() -> None:
    tree = {
        **MOCHA,
        "packages/mrc/package.json": manifest("@org/mrc", main="dist/rc.js"),
        ".mocharc.yml": "extends: '@org/mrc'",
    }
    found = full(tree)
    assert blocking(found) == [(ScanIssue.WORKSPACE_IMPORT, ".mocharc.yml", "extends")]
    assert [w.runner for w in found.warnings] == ["mocha"]


# ---------------------------------------------------------------- reading the packages


def test_an_unreadable_package_manifest_names_no_package() -> None:
    # the walk reports it (every package.json is read); the import is then a package's
    tree = {
        **ROOT,
        "packages/base/package.json": "{ not json",
        "packages/base/index.js": "",
        "jest.config.js": "module.exports = require('@org/base');",
    }
    assert [w.kind for w in full(tree).warnings] == [ScanIssue.UNREADABLE]


@pytest.mark.parametrize(
    "exports",
    [
        ["./lib/a.js", "./lib/b.js"],  # a fallback list: both count
        {".": [{"node": "./lib/a.js"}, "./lib/b.js"]},
        {"node": {"import": "./lib/a.js", "require": "./lib/b.js"}},  # nested conditions
    ],
)
def test_every_target_of_a_packages_exports_counts(exports: object) -> None:
    tree = {
        **ROOT,
        "packages/s/package.json": manifest("s", exports=exports),
        "packages/s/lib/a.js": "",
        "packages/s/lib/b.js": "",
        "jest.config.js": "module.exports = { setupFiles: ['s'] };",
    }
    assert full(tree).files == {"packages/s/lib/a.js", "packages/s/lib/b.js"}


@pytest.mark.parametrize(
    "exports",
    [
        {".": None},  # explicitly not exported: node fails, nothing loads
        {".": 3},
        {"./a": {"x": {"y": {"z": {"w": "./lib/a.js"}}}}},  # a subpath only
    ],
)
def test_an_exports_map_with_no_target_for_the_entry_falls_back_to_main(exports: object) -> None:
    tree = {
        **ROOT,
        "packages/s/package.json": manifest("s", exports=exports, main="lib/main.js"),
        "packages/s/lib/main.js": "",
        "packages/s/lib/a.js": "",
        "jest.config.js": "module.exports = { setupFiles: ['s'] };",
    }
    assert full(tree).files == {"packages/s/lib/main.js"}


@pytest.mark.parametrize("exports", ["./lib/main.js", {"require": "./lib/main.js"}])
def test_exports_for_the_package_itself_name_no_subpath(exports: object) -> None:
    tree = {
        **ROOT,
        "packages/s/package.json": manifest("s", exports=exports),
        "packages/s/lib/main.js": "",
        "packages/s/lib/other.js": "",
        "jest.config.js": "module.exports = { setupFiles: ['s/lib/other.js'] };",
    }
    assert full(tree).files == {"packages/s/lib/other.js"}


def test_an_exports_map_nested_past_the_depth_cap_blocks() -> None:
    exports: object = "./lib/a.js"
    for i in range(test_scan.MAX_DEPTH + 1):
        exports = {f"c{i}": exports}
    tree = {
        **ROOT,
        "packages/s/package.json": manifest("s", exports=exports),
        "packages/s/lib/a.js": "",
        "jest.config.js": "module.exports = { setupFiles: ['s'] };",
    }
    found = full(tree)
    assert blocking(found) == [(ScanIssue.WORKSPACE_IMPORT, "jest.config.js", "setupFiles")]


def test_package_manifests_past_the_cap_block(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(test_scan, "MAX_CONFIG_FILES", 3)
    tree = {f"packages/p{i}/package.json": manifest(f"p{i}") for i in range(4)}
    assert ScanIssue.TOO_MANY in {kind for kind, _, _ in blocking(full(tree))}


# ---------------------------------------------------------------- every extension that matches


def test_a_preset_with_a_json_and_a_js_file_counts_both() -> None:
    # jest tries `.json` first, the scan's own order puts `.js` first: both count
    tree = {
        **ROOT,
        "packages/p/package.json": manifest("@org/p"),
        "packages/p/jest-preset.json": json.dumps({"setupFiles": ["<rootDir>/a.js"]}),
        "packages/p/jest-preset.js": "module.exports = { setupFiles: ['<rootDir>/b.js'] };",
        "jest.config.js": "module.exports = { preset: '@org/p' };",
        "a.js": "",
        "b.js": "",
    }
    found = full(tree)
    assert {"packages/p/jest-preset.json", "packages/p/jest-preset.js"} <= found.configs
    assert found.files == {"a.js", "b.js"}


def test_a_setup_name_matching_several_extensions_counts_each() -> None:
    # jest tries `.mjs` before `.ts`; node `.js` before `.json`
    tree = {
        "jest.config.js": "module.exports = { setupFiles: ['./setup'] };",
        "setup.ts": "",
        "setup.mjs": "",
        "setup.json": "",
    }
    assert full(tree).files == {"setup.ts", "setup.mjs", "setup.json"}


# ---------------------------------------------------------------- spec review (P2-15f)


def test_internal_names_resolve_through_the_nearest_package_imports() -> None:
    # node and jest resolve `#name` through the `imports` of the package holding the file
    tree = {
        "package.json": json.dumps(
            {
                "name": "root",
                "imports": {
                    "#base": "./tools/base.js",
                    "#setup": {"node": "./tools/setup.js", "default": "./tools/setup2.js"},
                    "#env/*": "./envs/*.js",
                    "#pkg": "@org/setup",
                    "#lib": "lodash",  # another package: not repo code
                },
            }
        ),
        **SETUP_PACKAGE,
        "tools/base.js": "module.exports = { setupFilesAfterEnv: ['<rootDir>/tools/after.js'] };",
        "tools/setup.js": "",
        "tools/setup2.js": "",
        "tools/after.js": "",
        "envs/dom.js": "",
        "jest.config.js": "module.exports = { ...require('#base'),"
        " setupFiles: ['#setup', '#pkg', '#lib'],"
        " testEnvironment: '#env/dom' };",
    }
    found = full(tree)
    assert "tools/base.js" in found.configs
    assert found.files == {
        "tools/setup.js",
        "tools/setup2.js",
        "tools/after.js",
        "envs/dom.js",
        *ENTRIES,
    }
    assert blocking(found) == []


def test_internal_names_use_the_package_of_the_config() -> None:
    tree = {
        **ROOT,
        "packages/web/package.json": manifest("web", imports={"#setup": "./test/setup.js"}),
        "packages/web/test/setup.js": "",
        "packages/web/jest.config.js": "module.exports = { setupFiles: ['#setup'] };",
    }
    assert full(tree).files == {"packages/web/test/setup.js"}


@pytest.mark.parametrize(
    "imports",
    [
        None,  # no `imports`: node fails
        {"#other": "./x.js"},  # no entry for the name
        {"#setup": "./dist/setup.js"},  # a build output
    ],
)
def test_an_internal_name_that_cannot_be_read_blocks(imports: object) -> None:
    root: dict[str, object] = {"name": "root"}
    if imports is not None:
        root["imports"] = imports
    tree = {
        "package.json": json.dumps(root),
        "x.js": "",
        "jest.config.js": "module.exports = { setupFiles: ['#setup'] };",
    }
    assert [k for k, _, _ in blocking(full(tree))] == [ScanIssue.WORKSPACE_IMPORT]


@pytest.mark.parametrize(
    "extra",
    [
        {"packages/setup/index.js": ""},  # node never falls back to index when `main` is set
        {"packages/setup/lib/setup.ts": ""},  # the source of the build output
        {"examples/setup/package.json": manifest("@org/setup"), "examples/setup/index.js": ""},
        {"zz/setup/package.json": manifest("@org/setup"), "zz/setup/index.js": ""},  # read last
    ],
)
def test_other_files_never_stand_in_for_a_missing_entry(extra: dict[str, str]) -> None:
    tree = {
        **ROOT,
        "packages/setup/package.json": manifest(
            "@org/setup", main="lib/setup.js", module="index.js"
        ),
        **extra,
        "jest.config.js": "module.exports = { setupFiles: ['@org/setup'] };",
    }
    assert blocking(full(tree)) == [(ScanIssue.WORKSPACE_IMPORT, "jest.config.js", "setupFiles")]


def test_a_missing_target_of_any_exports_condition_blocks() -> None:
    # vitest takes `import`, jest `require`: the missing one may be the one that runs
    tree = {
        **ROOT,
        "packages/s/package.json": manifest(
            "s",
            exports={".": {"types": "./x.d.ts", "import": "./dist/x.mjs", "require": "./x.cjs"}},
        ),
        "packages/s/x.cjs": "",
        "jest.config.js": "module.exports = { setupFiles: ['s'] };",
    }
    found = full(tree)
    assert found.files == {"packages/s/x.cjs"}
    assert blocking(found) == [(ScanIssue.WORKSPACE_IMPORT, "jest.config.js", "setupFiles")]


@pytest.mark.parametrize(
    ("package", "entries"),
    [
        (
            manifest("@org/mocha-base", exports={".": {"import": "./i.mjs", "require": "./i.cjs"}}),
            {
                "packages/mb/i.mjs": "export default {};",
                "packages/mb/i.cjs": "module.exports = {};",
            },
        ),
        (
            manifest("@org/mocha-base", main="src/index.ts"),
            {"packages/mb/src/index.ts": "export default { require: ['./test/hooks.js'] };"},
        ),
    ],
)
def test_a_mocha_config_package_written_as_esm_or_typescript_is_read(
    package: str, entries: dict[str, str]
) -> None:
    tree = {
        **ROOT,
        "packages/mb/package.json": package,
        **entries,
        "test/hooks.js": "",
        ".mocharc.js": "module.exports = { ...require('@org/mocha-base'), spec: 'test/*.js' };",
    }
    found = full(tree)
    assert set(entries) <= found.configs
    assert blocking(found) == []


@pytest.mark.parametrize(
    ("value", "files"),
    [
        ("'<rootDir>/node_modules/@org/setup'", {"packages/setup/lib/main.js"}),  # a directory
        ("'<rootDir>/node_modules/@org/setup/lib/other.js'", {"packages/setup/lib/other.js"}),
        ("'<rootDir>/node_modules/x/node_modules/@org/setup'", {"packages/setup/lib/main.js"}),
        (
            "path.join(__dirname, 'node_modules/@org/setup/lib/extra.js')",
            {"packages/setup/lib/extra.js"},
        ),
    ],
)
def test_a_path_into_node_modules_naming_a_repo_package_is_read(
    value: str, files: set[str]
) -> None:
    # a path, not a name: node reads the file, or a directory's `main`, never `exports`
    tree = {
        **ROOT,
        **SETUP_PACKAGE,
        "jest.config.js": "const path = require('path');\n"
        f"module.exports = {{ setupFiles: [{value}] }};",
    }
    found = full(tree)
    assert (found.files, blocking(found)) == (files, [])


def test_a_path_into_node_modules_naming_a_built_repo_package_blocks() -> None:
    tree = {
        **ROOT,
        "packages/setup/package.json": manifest("@org/setup", main="dist/index.js"),
        "jest.config.js": "module.exports = { setupFiles: ['<rootDir>/node_modules/@org/setup'] };",
    }
    assert blocking(full(tree)) == [(ScanIssue.WORKSPACE_IMPORT, "jest.config.js", "setupFiles")]


@pytest.mark.parametrize("spec", ["path", "node:path", "fs/promises", "events"])
def test_node_builtins_are_never_a_repo_package(spec: str) -> None:
    tree = {
        **ROOT,
        "packages/path/package.json": manifest("path", main="dist/index.js"),
        "packages/fs/package.json": manifest("fs", main="dist/index.js"),
        "packages/events/package.json": manifest("events", main="dist/index.js"),
        "jest.config.js": f"const x = require('{spec}');\nmodule.exports = {{}};",
    }
    assert full(tree).warnings == ()


def test_a_package_exporting_null_loads_nothing_and_does_not_block() -> None:
    # node fails on `"."`: null; the scan does not fall back to `main`
    tree = {
        **ROOT,
        "packages/s/package.json": manifest("s", exports={".": None}, main="dist/x.js"),
        "jest.config.js": "module.exports = { setupFiles: ['s'] };",
    }
    assert full(tree).warnings == ()
