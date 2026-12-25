"""P2-15c (SPEC §11.2, D2): configs named by other configs and by scripts.

The static scan reads configs by name. These tests cover config files reached another way:
- a `-c` / `--config` argument in a package.json script that runs jest, vitest or mocha;
- jest `projects` and vitest `test.projects` entries (paths, globs, inline objects);
- a vitest workspace file's array and a project's `extends`.
They also cover a vite config's `test` section that is not written out in place (blocks),
a missing setup target (blocks), and presets whose `<rootDir>` / `./` names belong to the
project using them.
"""

from __future__ import annotations

import json

import pytest

from mpilot.policy.runner_config import parse_jest_show_config
from mpilot.policy.test_scan import (
    ScanIssue,
    SetupScan,
    build_classifier,
    setup_files,
)
from mpilot.testing.doubles import DictTree

COMMIT = "a" * 40


def full(files: dict[str, str]) -> SetupScan:
    return setup_files(DictTree(COMMIT, files))


def blocking(found: SetupScan) -> list[tuple[ScanIssue, str, str | None]]:
    return sorted((w.kind, w.path, w.key) for w in found.warnings if w.blocking)


def pkg(scripts: dict[str, str], **extra: object) -> str:
    return json.dumps({"name": "app", "scripts": scripts, **extra})


#: Without a rootDir of its own, a config's root is its own directory (jest).
CUSTOM_JEST = "module.exports = { rootDir: '..', setupFiles: ['<rootDir>/s.js'] };"


# ---------------------------------------------------------------- --config in scripts


@pytest.mark.parametrize(
    "script",
    [
        "jest -c config/unit.jest.js",
        "jest --config config/unit.jest.js --ci",
        "jest --config=config/unit.jest.js",
        'jest --config "config/unit.jest.js"',
        "jest --config 'config/unit.jest.js'",
        "cross-env CI=1 jest -c config/unit.jest.js",
        "jest -c ./config/unit.jest.js && eslint .",
    ],
)
def test_a_jest_config_named_by_a_script_is_read_in_full(script: str) -> None:
    found = full(
        {
            "package.json": pkg({"test": script}),
            "config/unit.jest.js": CUSTOM_JEST,
            "s.js": "",
        }
    )
    assert found.files == {"s.js"}
    assert found.configs == {"config/unit.jest.js"}
    assert blocking(found) == []


def test_every_script_counts_not_only_test() -> None:
    found = full(
        {
            "package.json": pkg({"test": "jest", "test:e2e": "jest -c e2e/e2e.jest.js"}),
            "e2e/e2e.jest.js": "module.exports = { globalSetup: './gs.js' };",
            "e2e/gs.js": "",
        }
    )
    assert found.files == {"e2e/gs.js"}


def test_a_script_in_a_package_resolves_from_that_package() -> None:
    found = full(
        {
            "packages/a/package.json": pkg({"test": "vitest run --config vitest.ci.ts"}),
            "packages/a/vitest.ci.ts": "export default { test: { setupFiles: ['./vs.ts'] } };",
            "packages/a/vs.ts": "",
        }
    )
    assert found.configs == {"packages/a/vitest.ci.ts"}
    assert found.files == {"packages/a/vs.ts"}


def test_the_runner_a_script_runs_labels_its_config() -> None:
    found = full(
        {
            "package.json": pkg({"test": "vitest run -c conf/v.ts", "unit": "jest -c conf/j.js"}),
            "conf/v.ts": "export default { test: { setupFiles: load() } };",
            "conf/j.js": "module.exports = { setupFiles: load() };",
        }
    )
    assert {(w.path, w.runner) for w in found.warnings} == {
        ("conf/v.ts", "vitest"),
        ("conf/j.js", "jest"),
    }


def test_a_mocha_config_named_by_a_script_is_a_test_config_and_read() -> None:
    # mocha resolves `./setup.js` from the directory it runs in (P2-15e), not the config's
    found = full(
        {
            "package.json": pkg({"test": "mocha --config test/mocha.custom.yml"}),
            "test/mocha.custom.yml": "require: ./setup.js\n",
            "setup.js": "",
        }
    )
    assert (found.configs, found.files) == ({"test/mocha.custom.yml"}, {"setup.js"})
    assert found.warnings == ()


@pytest.mark.parametrize(
    "value",
    ["$CONFIG", "${JEST_CONFIG:-jest.config.js}", "`pick`", "%CONFIG%", "'{\"setupFiles\":[]}'"],
)
def test_a_config_argument_that_needs_the_shell_blocks(value: str) -> None:
    found = full({"package.json": pkg({"test": f"jest --config {value}"})})
    assert blocking(found) == [(ScanIssue.UNREAD_VALUE, "package.json", "--config")]


def test_a_config_argument_naming_a_missing_file_blocks() -> None:
    found = full({"package.json": pkg({"test": "jest -c config/gone.js"})})
    assert blocking(found) == [(ScanIssue.MISSING, "package.json", "--config")]


@pytest.mark.parametrize(
    "script",
    [
        "node build.js -c config/x.js",  # not a test runner
        "eslint -c .eslintrc.js . && jest",  # the flag belongs to eslint
        "jest\neslint -c .eslintrc.js .",  # a new line is a new command
        "tsc -p tsconfig.json",
    ],
)
def test_a_config_flag_of_another_tool_is_not_read(script: str) -> None:
    found = full({"package.json": pkg({"test": script}), "config/x.js": "", ".eslintrc.js": ""})
    assert (found.configs, found.warnings) == (frozenset(), ())


def test_scripts_in_a_fixture_package_do_not_block() -> None:
    found = full({"tests/fixtures/app/package.json": pkg({"test": "jest -c $X"})})
    assert [w.blocking for w in found.warnings] == [False]


# ---------------------------------------------------------------- jest projects


@pytest.mark.parametrize("form", ["json", "js"])
def test_jest_project_entries_name_config_files(form: str) -> None:
    projects = [
        "<rootDir>/packages/a/jest.custom.js",
        "<rootDir>/libs/*",
        "<rootDir>/apps/*/jest.unit.js",
        {"displayName": "inline", "setupFiles": ["<rootDir>/inline.js"]},
    ]
    files = {
        "packages/a/jest.custom.js": "module.exports = { setupFiles: ['<rootDir>/a.js'] };",
        "packages/a/a.js": "",
        "libs/b/jest.config.js": "module.exports = { globalSetup: './b.js' };",
        "libs/b/b.js": "",
        "apps/web/jest.unit.js": "module.exports = { setupFilesAfterEnv: ['./w.js'] };",
        "apps/web/w.js": "",
        "apps/web/src/jest.unit.js.bak": "",
        "inline.js": "",
    }
    if form == "json":
        files["package.json"] = json.dumps({"name": "app", "jest": {"projects": projects}})
    else:
        files["jest.config.js"] = f"module.exports = {{ projects: {json.dumps(projects)} }};"
    found = full(files)
    assert found.files == {"packages/a/a.js", "libs/b/b.js", "apps/web/w.js", "inline.js"}
    assert found.configs == {"packages/a/jest.custom.js", "apps/web/jest.unit.js"}
    assert blocking(found) == []


def test_projects_built_at_run_time_block() -> None:
    found = full({"jest.config.js": "module.exports = { projects: glob.sync('pkgs/*') };"})
    assert blocking(found) == [(ScanIssue.UNREAD_VALUE, "jest.config.js", "projects")]


def test_a_spread_into_projects_blocks() -> None:
    found = full(
        {"jest.config.js": "module.exports = { projects: [...others, './a'] };", "a/x.js": ""}
    )
    assert blocking(found) == [(ScanIssue.UNREAD_VALUE, "jest.config.js", "projects")]


def test_a_projects_constant_is_followed() -> None:
    found = full(
        {
            "jest.config.js": (
                "const projects = ['<rootDir>/p/jest.p.js'];\nmodule.exports = { projects };"
            ),
            "p/jest.p.js": "module.exports = { setupFiles: ['./s.js'] };",
            "p/s.js": "",
        }
    )
    assert found.files == {"p/s.js"}


def test_a_missing_project_path_blocks_and_an_empty_glob_does_not() -> None:
    found = full(
        {"jest.config.js": "module.exports = { projects: ['./gone.js', '<rootDir>/none/*'] };"}
    )
    assert blocking(found) == [(ScanIssue.MISSING, "jest.config.js", "projects")]


def test_a_negated_glob_names_nothing() -> None:
    found = full({"jest.config.js": "module.exports = { projects: ['!./skip/**', '!./b'] };"})
    assert found.warnings == ()


def test_a_project_outside_the_tree_is_reported_not_followed() -> None:
    found = full({"jest.config.js": "module.exports = { projects: ['../elsewhere/jest.js'] };"})
    assert [(w.kind, w.blocking) for w in found.warnings] == [(ScanIssue.OUTSIDE, False)]


# ---------------------------------------------------------------- vitest workspaces and extends


@pytest.mark.parametrize(
    "workspace",
    [
        "export default defineWorkspace(['packages/*', 'apps/web/vitest.custom.ts']);",
        "export default ['packages/*', 'apps/web/vitest.custom.ts'];",
        "const w = ['packages/*', 'apps/web/vitest.custom.ts'];\nexport default w;",
        "module.exports = ['packages/*', 'apps/web/vitest.custom.ts'];",
    ],
)
def test_a_workspace_array_names_config_files(workspace: str) -> None:
    found = full(
        {
            "vitest.workspace.ts": "import { defineWorkspace } from 'vitest/config';\n" + workspace,
            "apps/web/vitest.custom.ts": "export default { test: { setupFiles: ['./w.ts'] } };",
            "apps/web/w.ts": "",
            "packages/a/vitest.config.ts": "export default { test: { setupFiles: ['./a.ts'] } };",
            "packages/a/a.ts": "",
        }
    )
    assert found.files == {"apps/web/w.ts", "packages/a/a.ts"}
    assert "apps/web/vitest.custom.ts" in found.configs
    assert blocking(found) == []


def test_a_json_workspace_names_config_files() -> None:
    found = full(
        {
            "vitest.workspace.json": json.dumps(["apps/web/vitest.custom.ts"]),
            "apps/web/vitest.custom.ts": "export default { test: { setupFiles: ['./w.ts'] } };",
            "apps/web/w.ts": "",
        }
    )
    assert found.files == {"apps/web/w.ts"}


def test_inline_workspace_projects_and_extends_are_read() -> None:
    found = full(
        {
            "vitest.workspace.ts": (
                "export default defineWorkspace([\n"
                "  { extends: './configs/base.vite.ts', test: { setupFiles: ['./i.ts'] } },\n"
                "  defineProject({ extends: true, test: { globalSetup: './g.ts' } }),\n"
                "]);"
            ),
            "configs/base.vite.ts": "export default { test: { setupFiles: ['./b.ts'] } };",
            "configs/b.ts": "",
            "i.ts": "",
            "g.ts": "",
        }
    )
    assert found.files == {"i.ts", "g.ts", "configs/b.ts"}
    assert found.configs == {"configs/base.vite.ts"}
    assert blocking(found) == []


def test_vitest_test_projects_are_read() -> None:
    found = full(
        {
            "vitest.config.ts": (
                "export default { test: { projects: ['packages/*/vitest.unit.ts'] } };"
            ),
            "packages/a/vitest.unit.ts": "export default { test: { setupFiles: ['./u.ts'] } };",
            "packages/a/u.ts": "",
        }
    )
    assert found.files == {"packages/a/u.ts"}


def test_a_workspace_built_at_run_time_blocks() -> None:
    found = full({"vitest.workspace.ts": "export default defineWorkspace(await list());"})
    assert blocking(found) == [(ScanIssue.UNREAD_VALUE, "vitest.workspace.ts", "projects")]


def test_a_named_export_in_a_workspace_file_is_not_the_workspace() -> None:
    found = full({"vitest.workspace.ts": "export const x = compute();\nexport default [];"})
    assert found.warnings == ()


def test_projects_inherit_the_runner_of_the_config_naming_them() -> None:
    found = full(
        {
            "vitest.workspace.ts": "export default ['apps/web/vitest.custom.ts'];",
            "apps/web/vitest.custom.ts": "export default { test: { setupFiles: load() } };",
        }
    )
    assert [(w.path, w.runner) for w in found.warnings] == [("apps/web/vitest.custom.ts", "vitest")]


# ---------------------------------------------------------------- vite test sections


@pytest.mark.parametrize(
    "test_value",
    ["shared", "makeTest()", "{ ...shared, globals: true }", "{ ...shared }"],
)
def test_a_vite_test_section_not_written_in_place_blocks(test_value: str) -> None:
    found = full(
        {
            "vite.config.ts": (
                "import { shared } from './test-shared';\n"
                f"export default {{ plugins: [], test: {test_value} }};"
            ),
            "test-shared.ts": "export const shared = { setupFiles: ['./s.ts'] };",
        }
    )
    assert blocking(found) == [(ScanIssue.UNREAD_MENTION, "vite.config.ts", "test")]


def test_a_vite_test_section_written_in_place_is_read() -> None:
    found = full(
        {
            "vite.config.ts": "export default { test: { setupFiles: ['./s.ts'] } };",
            "s.ts": "",
        }
    )
    assert (found.files, blocking(found)) == ({"s.ts"}, [])


def test_a_vitest_config_test_section_from_an_import_is_followed_not_blocked() -> None:
    found = full(
        {
            "vitest.config.ts": "import { shared } from './t';\nexport default { test: shared };",
            "t.ts": "export const shared = { setupFiles: ['./s.ts'] };",
            "s.ts": "",
        }
    )
    assert (found.files, blocking(found)) == ({"s.ts"}, [])


# ---------------------------------------------------------------- missing targets and presets


@pytest.mark.parametrize(
    "option",
    ["setupFiles: ['./gone.js']", "globalSetup: '<rootDir>/gone.js'", "preset: './gone.js'"],
)
def test_a_missing_target_blocks(option: str) -> None:
    found = full({"jest.config.js": f"module.exports = {{ {option} }};"})
    assert [(w.kind, w.blocking) for w in found.warnings] == [(ScanIssue.MISSING, True)]


def test_a_missing_setup_target_in_a_fixture_does_not_block() -> None:
    found = full({"fixtures/app/jest.config.js": "module.exports = { setupFiles: ['./x.js'] };"})
    assert [(w.kind, w.blocking) for w in found.warnings] == [(ScanIssue.MISSING, False)]


@pytest.mark.parametrize("name", ["'<rootDir>/jest.setup.js'", "'./jest.setup.js'"])
def test_a_shared_preset_names_files_of_the_projects_using_it(name: str) -> None:
    # Recorded with jest 29.7: a preset's `./x` and `<rootDir>/x` are the using project's.
    found = full(
        {
            "packages/web/package.json": json.dumps(
                {"name": "web", "jest": {"preset": "../../tools/jest-preset.js"}}
            ),
            "packages/web/jest.setup.js": "",
            "packages/api/jest.setup.js": "",
            "tools/jest-preset.js": f"module.exports = {{ setupFiles: [{name}] }};",
        }
    )
    assert found.files == {"packages/web/jest.setup.js", "packages/api/jest.setup.js"}
    assert blocking(found) == []


def test_a_missing_target_is_waived_with_the_resolved_config_only_for_setup_options() -> None:
    document = {
        "configs": [{"rootDir": "/workspace", "setupFiles": []}],
        "globalConfig": {},
        "version": "29.7.0",
    }
    resolved = parse_jest_show_config(
        json.dumps(document), frozenset(), command="npm test", exit_code=0
    )
    tree = DictTree(
        COMMIT,
        {
            "old/jest.config.js": "module.exports = { setupFiles: ['./gone.js'] };",
            "jest.config.js": "module.exports = { preset: './gone-preset.js' };",
        },
    )
    build = build_classifier(tree, resolved=resolved, test_cmd="npm test")
    assert [(w.path, w.key) for w in build.blocking] == [("jest.config.js", "preset")]


# ---------------------------------------------------------------- odd shapes and helpers


def test_a_workspace_exported_from_an_unknown_call_blocks() -> None:
    found = full({"vitest.workspace.ts": "export default makeWorkspace(['packages/*']);"})
    assert blocking(found) == [(ScanIssue.UNREAD_VALUE, "vitest.workspace.ts", "projects")]


def test_odd_json_project_entries_block_and_booleans_name_nothing() -> None:
    found = full(
        {"package.json": json.dumps({"jest": {"projects": [5, True, None]}, "scripts": []})}
    )
    assert [(w.kind, w.key) for w in found.warnings if w.blocking] == [
        (ScanIssue.UNREAD_VALUE, "projects"),
        (ScanIssue.UNREAD_VALUE, "projects"),
    ]


def test_odd_package_json_shapes_are_tolerated() -> None:
    found = full(
        {
            "package.json": json.dumps({"scripts": {"test": 5, "lint": None}}),
            "a/package.json": "[1, 2]",
        }
    )
    assert found.warnings == ()


def test_deep_projects_nesting_blocks() -> None:
    found = full({"jest.config.js": "module.exports = { projects: " + "[" * 40 + "]" * 40 + " };"})
    assert [w.kind for w in found.warnings] == [ScanIssue.TOO_DEEP]


def test_a_project_already_found_by_name_is_read_once() -> None:
    found = full(
        {
            "jest.config.js": "module.exports = { projects: ['<rootDir>/libs/b/jest.config.js'] };",
            "libs/b/jest.config.js": "module.exports = { setupFiles: ['./s.js'] };",
            "libs/b/s.js": "",
        }
    )
    assert found.files == {"libs/b/s.js"}
    assert found.warnings == ()


def test_an_extended_vite_config_stays_an_embedding_file() -> None:
    found = full(
        {
            "vitest.workspace.ts": "export default [{ extends: './vite.config.ts' }];",
            "vite.config.ts": "export default { test: { setupFiles: ['./s.ts'] } };",
            "s.ts": "",
        }
    )
    assert (found.files, found.configs) == ({"s.ts"}, frozenset())


def test_a_preset_name_going_up_is_not_looked_up_anywhere() -> None:
    found = full(
        {
            "a/b/jest-preset.js": "module.exports = { setupFiles: ['<rootDir>/../up.js'] };",
            "c/d/up.js": "",  # would match a suffix search for `up.js`, not for `../up.js`
        }
    )
    assert found.files == frozenset()
    assert [(w.kind, w.blocking) for w in found.warnings] == [(ScanIssue.MISSING, True)]


@pytest.mark.parametrize(
    ("glob", "matches", "misses"),
    [
        ("pkgs/*/jest.js", ["pkgs/a/jest.js"], ["pkgs/a/b/jest.js", "pkgs/jest.js"]),
        ("pkgs/**/jest.js", ["pkgs/jest.js", "pkgs/a/b/jest.js"], ["other/jest.js"]),
        ("pkgs/**", ["pkgs/a/b/jest.js"], ["pkgsx/a.js"]),
        ("pkgs/?/jest.js", ["pkgs/a/jest.js"], ["pkgs/ab/jest.js"]),
        ("pkgs/{a,b}/jest.js", ["pkgs/a/jest.js", "pkgs/b/jest.js"], ["pkgs/c/jest.js"]),
        ("pkgs/[ab]/jest.js", ["pkgs/a/jest.js"], ["pkgs/c/jest.js"]),
        ("pkgs/[!a]/jest.js", ["pkgs/c/jest.js"], ["pkgs/a/jest.js", "pkgs///jest.js"]),
        ("pkgs/[a-c]/jest.js", ["pkgs/b/jest.js"], ["pkgs/d/jest.js"]),
        ("pkgs/a.b/[x/jest.js", ["pkgs/a.b/[x/jest.js"], ["pkgs/aXb/[x/jest.js"]),
    ],
)
def test_globs_match_like_jest_and_vitest(glob: str, matches: list[str], misses: list[str]) -> None:
    from mpilot.policy.test_scan import _glob_regex

    regex = _glob_regex(glob)
    assert all(regex.fullmatch(m) for m in matches)
    assert not any(regex.fullmatch(m) for m in misses)


# ---------------------------------------------------------------- review scenarios (P2-15c)


@pytest.mark.parametrize(
    "named",
    [
        "module.exports = require('./base.js');",
        "const base = require('./base');\nmodule.exports = { ...base };",
        "import base from './base.js';\nexport default base;",
    ],
)
def test_a_config_named_by_a_script_follows_its_imports(named: str) -> None:
    found = full(
        {
            "package.json": pkg({"test": "jest -c config/unit.cfg.js"}),
            "config/unit.cfg.js": named,
            "config/base.js": "module.exports = { setupFiles: ['./s.js'] };",
            "config/s.js": "",
        }
    )
    assert found.files == {"config/s.js"}
    assert blocking(found) == []


def test_a_project_config_follows_its_imports() -> None:
    found = full(
        {
            "jest.config.js": "module.exports = { projects: ['<rootDir>/apps/a/unit.cfg.js'] };",
            "apps/a/unit.cfg.js": "module.exports = require('./base.js');",
            "apps/a/base.js": "module.exports = { globalSetup: './gs.js' };",
            "apps/a/gs.js": "",
        }
    )
    assert found.files == {"apps/a/gs.js"}
    assert blocking(found) == []


@pytest.mark.parametrize(
    "files",
    [
        {
            "vitest.config.ts": "export default { test: { workspace: ['apps/w/vt.custom.ts'] } };",
        },
        {
            "package.json": pkg({"test": "vitest --workspace tools/ws.ts"}),
            "tools/ws.ts": "export default ['../apps/w/vt.custom.ts'];",
        },
        {
            "package.json": pkg({"test": "vitest --workspace=tools/ws.ts"}),
            "tools/ws.ts": "export default ['../apps/w/vt.custom.ts'];",
        },
    ],
)
def test_vitest_workspaces_named_in_config_or_on_the_command_line_are_read(
    files: dict[str, str],
) -> None:
    found = full(
        {
            **files,
            "apps/w/vt.custom.ts": "export default { test: { setupFiles: ['./s.ts'] } };",
            "apps/w/s.ts": "",
        }
    )
    assert found.files == {"apps/w/s.ts"}
    assert "apps/w/vt.custom.ts" in found.configs
    assert blocking(found) == []


@pytest.mark.parametrize(
    ("script", "configs"),
    [
        ("jest --projects a/unit.cfg.js b/unit.cfg.js", {"a/unit.cfg.js", "b/unit.cfg.js"}),
        ("jest --projects=a/unit.cfg.js --projects b", {"a/unit.cfg.js"}),  # b: by name
    ],
)
def test_jest_projects_on_the_command_line_are_read(script: str, configs: set[str]) -> None:
    found = full(
        {
            "package.json": pkg({"test": script}),
            "a/unit.cfg.js": "module.exports = { setupFiles: ['./s.js'] };",
            "a/s.js": "",
            "b/unit.cfg.js": "module.exports = { setupFiles: ['./u.js'] };",
            "b/u.js": "",
            "b/jest.config.js": "module.exports = { setupFiles: ['./s.js'] };",
            "b/s.js": "",
        }
    )
    assert found.configs == configs
    assert {"a/s.js", "b/s.js"} <= found.files
    assert ("b/u.js" in found.files) == ("b/unit.cfg.js" in configs)
    assert blocking(found) == []


@pytest.mark.parametrize(
    "caller",
    [
        "npm test -- --config cfg/unit.cfg.js",
        "npm run test -- -c cfg/unit.cfg.js",
        "yarn test --config cfg/unit.cfg.js",
        "pnpm run test -- --config=cfg/unit.cfg.js",
        "npm t -- -c cfg/unit.cfg.js",
    ],
)
def test_flags_passed_through_a_package_manager_reach_the_called_runner(caller: str) -> None:
    found = full(
        {
            "package.json": pkg({"test": "jest", "test:unit": caller}),
            "cfg/unit.cfg.js": CUSTOM_JEST,
            "s.js": "",
        }
    )
    assert found.files == {"s.js"}
    assert found.configs == {"cfg/unit.cfg.js"}
    assert blocking(found) == []


def test_a_passed_flag_whose_script_runs_two_runners_blocks() -> None:
    found = full({"package.json": pkg({"test": "jest && vitest", "ci": "npm test -- -c x.js"})})
    assert blocking(found) == [(ScanIssue.UNREAD_VALUE, "package.json", "--config")]


def test_a_passed_flag_whose_script_runs_no_runner_is_not_read() -> None:
    found = full({"package.json": pkg({"lint": "eslint", "ci": "npm run lint -- -c x.js"})})
    assert (found.configs, found.warnings) == (frozenset(), ())


def test_a_script_with_unbalanced_quotes_naming_a_config_blocks() -> None:
    found = full({"package.json": pkg({"test": "jest --config 'unclosed"})})
    assert blocking(found) == [(ScanIssue.UNREAD_VALUE, "package.json", "--config")]


def test_a_config_flag_without_its_value_blocks() -> None:
    found = full({"package.json": pkg({"test": "jest --ci --config"})})
    assert blocking(found) == [(ScanIssue.UNREAD_VALUE, "package.json", "--config")]


def test_a_preset_names_files_both_near_it_and_in_the_projects_using_it() -> None:
    # Nx: each project's jest.config.js presets the root jest.preset.js.
    found = full(
        {
            "jest.preset.js": "module.exports = { setupFiles: ['./jest.setup.js'] };",
            "jest.setup.js": "",
            "apps/a/jest.config.js": "module.exports = { preset: '../../jest.preset.js' };",
            "apps/a/jest.setup.js": "",
        }
    )
    assert found.files == {"jest.setup.js", "apps/a/jest.setup.js"}
    assert blocking(found) == []


def test_a_base_config_found_by_name_and_imported_names_files_of_its_users() -> None:
    found = full(
        {
            "jest.base.config.js": "module.exports = { setupFiles: ['<rootDir>/setup.js'] };",
            "apps/a/jest.config.js": (
                "const base = require('../../jest.base.config.js');\nmodule.exports = { ...base };"
            ),
            "apps/a/setup.js": "",
        }
    )
    assert found.files == {"apps/a/setup.js"}
    assert blocking(found) == []


def test_an_inline_project_root_under_rootdir_is_resolved() -> None:
    found = full(
        {
            "jest.config.js": (
                "module.exports = { projects: [{ rootDir: '<rootDir>/packages/a',"
                " setupFiles: ['<rootDir>/s.js'] }] };"
            ),
            "packages/a/s.js": "",
        }
    )
    assert found.files == {"packages/a/s.js"}
    assert blocking(found) == []


@pytest.mark.parametrize(
    "value",
    [
        "'<rootDir>/node_modules/jest-extended/all.js'",
        "'./node_modules/x/setup.js'",
        "'.yarn/cache/x/setup.js'",
        "'@testing-library/jest-dom'",
    ],
)
def test_installed_package_targets_do_not_block(value: str) -> None:
    found = full({"jest.config.js": f"module.exports = {{ setupFilesAfterEnv: [{value}] }};"})
    assert (found.files, found.warnings) == (frozenset(), ())


@pytest.mark.parametrize("script", ["mocha -c", "mocha -c test/x.spec.js", "mocha --colors"])
def test_mocha_dash_c_means_color_not_config(script: str) -> None:
    found = full({"package.json": pkg({"test": script}), "test/x.spec.js": ""})
    assert (found.configs, found.warnings) == (frozenset(), ())


@pytest.mark.parametrize("name", ["'airbnb'", "'@acme/vitest-base'", "true"])
def test_an_extends_package_name_names_nothing(name: str) -> None:
    found = full({"vitest.workspace.ts": f"export default [{{ extends: {name} }}];"})
    assert (found.configs, blocking(found)) == (frozenset(), [])


@pytest.mark.parametrize("value", ["/\\.svg$/", "'unit'", "true", "{ setupFiles: [] }"])
def test_a_vite_test_value_written_in_place_does_not_block(value: str) -> None:
    found = full({"vite.config.ts": f"export default {{ plugins: [], test: {value} }};"})
    assert blocking(found) == []


@pytest.mark.parametrize(
    "script", ["jest && prettier -c .", "prettier -c . && jest", "jest || stylelint -c x.json"]
)
def test_a_flag_after_a_command_separator_belongs_to_its_own_command(script: str) -> None:
    found = full({"package.json": pkg({"test": script})})
    assert (found.configs, found.warnings) == (frozenset(), ())


@pytest.mark.parametrize(
    "glob",
    ["packages/+(a|b)/jest.cfg.js", "packages/@(a)/jest.cfg.js", "{packages/a,b}/jest.cfg.js"],
)
def test_a_project_glob_the_scan_cannot_match_blocks(glob: str) -> None:
    found = full({"jest.config.js": f"module.exports = {{ projects: ['{glob}'] }};"})
    assert blocking(found) == [(ScanIssue.UNREAD_VALUE, "jest.config.js", "projects")]


@pytest.mark.parametrize(
    "caller",
    [
        "npm test -w packages/a -- -c x.js",
        "npm --workspace=packages/a run test -- --config x.js",
        "npm --loglevel=silent test -- -c x.js",
        "pnpm --filter a test -c x.js",
        "yarn workspace a test --config x.js",
        "npm run -- -c x.js",
    ],
)
def test_a_flag_passed_to_a_script_the_scan_cannot_place_blocks(caller: str) -> None:
    found = full({"package.json": pkg({"test": "jest", "ci": caller}), "x.js": ""})
    assert blocking(found) == [(ScanIssue.UNREAD_VALUE, "package.json", "--config")]


@pytest.mark.parametrize(
    "caller",
    [
        "npm --workspace packages/a run build",  # a package-manager option, nothing passed on
        "npm -w a test -- --ci",
        "pnpm -r --filter a build",
        "yarn workspaces foreach run build",
    ],
)
def test_a_package_manager_option_alone_does_not_block(caller: str) -> None:
    found = full({"package.json": pkg({"test": "jest", "ci": caller})})
    assert (found.configs, found.warnings) == (frozenset(), ())


def test_a_preset_with_a_computed_import_still_resolves_names_for_its_users() -> None:
    found = full(
        {
            "jest-preset.js": (
                "const env = require(process.env.CI ? 'pkg-a' : 'pkg-b');\n"
                "module.exports = { preset: '<rootDir>/base.js' };"
            ),
            "packages/a/base.js": "module.exports = {};",
        }
    )
    assert "packages/a/base.js" in found.configs
    assert blocking(found) == []


def test_a_project_inside_installed_packages_does_not_block() -> None:
    found = full(
        {"jest.config.js": "module.exports = { projects: ['<rootDir>/node_modules/x/jest.js'] };"}
    )
    assert (found.configs, found.warnings) == (frozenset(), ())


def test_a_module_a_config_loads_resolves_its_own_preset_for_the_project_using_it() -> None:
    found = full(
        {
            "apps/a/jest.config.js": "module.exports = { preset: '../../tools/base.js' };",
            "tools/base.js": "module.exports = { preset: '<rootDir>/inner.js' };",
            "apps/a/inner.js": "module.exports = {};",
        }
    )
    assert "apps/a/inner.js" in found.configs
    assert blocking(found) == []


# ---------------------------------------------------------------- second review (P2-15c)


def test_a_preset_with_an_unread_use_still_resolves_its_own_preset_for_its_users() -> None:
    found = full(
        {
            "jest-preset.js": (
                "const config = { preset: '<rootDir>/inner.js' };\n"
                "const peek = config.setupFiles;\n"
                "module.exports = config;"
            ),
            "packages/a/inner.js": "module.exports = {};",
        }
    )
    assert "packages/a/inner.js" in found.configs
    assert blocking(found) == [(ScanIssue.UNREAD_MENTION, "jest-preset.js", "setupFiles")]


def test_a_presets_own_import_is_resolved_next_to_it_only() -> None:
    found = full(
        {
            "jest.preset.js": "const { m } = require('./utils');\nmodule.exports = { m };",
            "utils.js": "module.exports = { m: {} };",
            "jest.config.js": "module.exports = { preset: './jest.preset.js' };",
            "src/utils/index.ts": "import x from '../x';\nexport default x;",
            "src/x.ts": "",
        }
    )
    assert found.configs == {"jest.preset.js", "utils.js"}
    assert blocking(found) == []


@pytest.mark.parametrize(("name", "source"), [("./shared.js", "shared.ts"), ("./s.mjs", "s.mts")])
def test_an_esm_import_of_the_emitted_name_finds_the_typescript_source(
    name: str, source: str
) -> None:
    found = full(
        {
            "vitest.config.ts": f"import {{ shared }} from '{name}';\nexport default shared;",
            source: "export const shared = { test: { setupFiles: ['./s.ts'] } };",
            "s.ts": "",
        }
    )
    assert (found.configs, found.files, blocking(found)) == ({source}, {"s.ts"}, [])


def test_a_versioned_npx_runner_is_read() -> None:
    found = full(
        {
            "package.json": pkg({"test": "npx jest@29 -c cfg/unit.cfg.js"}),
            "cfg/unit.cfg.js": CUSTOM_JEST,
            "s.js": "",
        }
    )
    assert (found.configs, found.files, blocking(found)) == ({"cfg/unit.cfg.js"}, {"s.js"}, [])


@pytest.mark.parametrize(
    "value", ["shared as any", "(shared)", "shared satisfies object", "shared!"]
)
def test_a_vite_test_section_behind_a_type_assertion_blocks(value: str) -> None:
    found = full(
        {
            "vite.config.ts": (
                f"import {{ shared }} from './t';\nexport default {{ plugins: [], test: {value} }};"
            ),
            "t.ts": "export const shared = { setupFiles: ['./s.ts'] };",
        }
    )
    assert blocking(found) == [(ScanIssue.UNREAD_MENTION, "vite.config.ts", "test")]


def test_a_vite_test_object_behind_a_type_assertion_is_read() -> None:
    found = full(
        {
            "vite.config.ts": "export default { test: ({ setupFiles: ['./s.ts'] }) as any };",
            "s.ts": "",
        }
    )
    assert (found.files, blocking(found)) == ({"s.ts"}, [])


def test_a_vitest_extends_path_without_dot_slash_is_a_path() -> None:
    found = full(
        {
            "vitest.config.ts": (
                "export default { test: { projects: ["
                "{ extends: 'configs/vitest.base.ts', test: { name: 'unit' } }] } };"
            ),
            "configs/vitest.base.ts": "export default { test: { setupFiles: ['./setup.ts'] } };",
            "configs/setup.ts": "",
        }
    )
    assert (found.configs, found.files) == ({"configs/vitest.base.ts"}, {"configs/setup.ts"})
    assert blocking(found) == []


@pytest.mark.parametrize(
    "script",
    [
        "jest -c cfg/unit.cfg.js -t 'login|logout'",
        'jest -c cfg/unit.cfg.js --testNamePattern "a && b"',
        "jest -c cfg/unit.cfg.js > out.txt",
        "(jest -c cfg/unit.cfg.js)",
        "tsc;jest -c cfg/unit.cfg.js",
        "tsc\njest -c cfg/unit.cfg.js",
    ],
)
def test_separators_inside_quotes_do_not_split_a_command(script: str) -> None:
    found = full(
        {"package.json": pkg({"test": script}), "cfg/unit.cfg.js": CUSTOM_JEST, "s.js": ""}
    )
    assert (found.configs, found.files, blocking(found)) == ({"cfg/unit.cfg.js"}, {"s.js"}, [])


def test_unbalanced_quotes_in_a_script_without_a_config_flag_do_not_block() -> None:
    found = full({"package.json": pkg({"test": "jest -t 'unclosed"})})
    assert found.warnings == ()
