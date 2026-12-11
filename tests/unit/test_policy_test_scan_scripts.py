"""P2-15g (SPEC §11.2, D2): script commands and vite exports the P2-15c review found unread.

A package.json script can hand a runner a config or a setup file in more ways than
`jest -c x`: through a wrapper or variables before the command, inside a quoted argument, via
another script, or as a command-line setup option. Each is read, or the scan blocks when it
cannot tell where the flag lands. A vite config whose whole export is built elsewhere blocks,
and `.push` onto `projects` is read. A runner flag of another tool still reads nothing.
"""

from __future__ import annotations

import json

import pytest

from mpilot.policy.runner_config import parse_jest_show_config
from mpilot.policy.test_scan import ScanIssue, SetupScan, build_classifier, setup_files
from mpilot.testing.doubles import DictTree

COMMIT = "a" * 40

#: A config the scan does not find by name, and the setup file it names.
CFG = {
    "jest.ci.js": "module.exports = { setupFilesAfterEnv: ['<rootDir>/ci-env.js'] };",
    "ci-env.js": "",
}


def full(files: dict[str, str]) -> SetupScan:
    return setup_files(DictTree(COMMIT, files))


def blocking(found: SetupScan) -> list[tuple[ScanIssue, str, str | None]]:
    return sorted((w.kind, w.path, w.key) for w in found.warnings if w.blocking)


def pkg(scripts: dict[str, str]) -> str:
    return json.dumps({"name": "app", "scripts": scripts})


def scripts(**named: str) -> SetupScan:
    return full({"package.json": pkg({"test": "jest", **named}), **CFG})


def read_cfg(found: SetupScan) -> bool:
    return (found.configs, found.files, blocking(found)) == ({"jest.ci.js"}, {"ci-env.js"}, [])


def blocked(found: SetupScan, key: str = "--config") -> bool:
    return blocking(found) == [(ScanIssue.UNREAD_VALUE, "package.json", key)]


def nothing(found: SetupScan) -> bool:
    return (found.configs, found.files, found.warnings) == (frozenset(), frozenset(), ())


# ---------------------------------------------------------------- wrappers and variables (N1)


@pytest.mark.parametrize(
    "script",
    [
        "cross-env CI=true npm test -- -c jest.ci.js",
        "CI=true yarn test --config jest.ci.js",
        "dotenv -e .env.ci -- yarn test -c jest.ci.js",
        "CI=1 NODE_ENV=test jest -c jest.ci.js",
        "cross-env CI=1 jest -c jest.ci.js",
        "nyc --reporter=lcov jest -c jest.ci.js",
        "c8 -r text vitest --config jest.ci.js",
        "node --inspect-brk node_modules/.bin/jest -c jest.ci.js",
        "node node_modules/jest/bin/jest.js -c jest.ci.js",
        "tsx node_modules/vitest/vitest.mjs --config jest.ci.js",
        "time npm test -- -c jest.ci.js",
        "npx --yes jest@29.7.0 -c jest.ci.js",
    ],
)
def test_a_wrapper_or_variables_before_the_command_are_seen_through(script: str) -> None:
    assert read_cfg(scripts(ci=script))


# ---------------------------------------------------------------- runners inside arguments (N2)


@pytest.mark.parametrize(
    "script",
    [
        'concurrently "jest -c jest.ci.js" "tsc -w"',
        "start-server-and-test start http://localhost:3000 'jest -c jest.ci.js'",
        "sh -c 'jest -c jest.ci.js'",
        "bash -c 'CI=1 npm test -- -c jest.ci.js'",
        'cross-env-shell "jest -c jest.ci.js"',
        "npm-run-all --parallel \"jest -c jest.ci.js\" 'tsc'",
        "npx -c 'jest -c jest.ci.js'",
        "FLAG=1; jest -c jest.ci.js",
    ],
)
def test_a_runner_inside_a_quoted_argument_is_read(script: str) -> None:
    assert read_cfg(scripts(ci=script))


def test_scripts_nested_in_arguments_past_the_cap_block() -> None:
    script = "jest -c jest.ci.js"
    for _ in range(6):
        script = "sh -c " + json.dumps(script)
    assert blocked(scripts(ci=script))


# ---------------------------------------------------------------- package managers (N3, M4)


@pytest.mark.parametrize(
    "script",
    [
        "yarn jest -c jest.ci.js",
        "pnpm jest --config jest.ci.js",
        "pnpm exec jest -c jest.ci.js",
        "npm exec -- jest -c jest.ci.js",
        "npm exec --yes -- jest -c jest.ci.js",
        "yarn dlx jest -c jest.ci.js",
    ],
)
def test_a_runner_a_package_manager_runs_as_a_binary_is_read(script: str) -> None:
    assert read_cfg(full({"package.json": pkg({"ci": script}), **CFG}))


def test_a_flag_passed_through_a_chain_of_scripts_reaches_the_runner() -> None:
    found = full(
        {
            "package.json": pkg(
                {
                    "test": "yarn test:unit",
                    "test:unit": "cross-env CI=1 npm run test:jest",
                    "test:jest": "jest",
                    "test:ci": "yarn test --config jest.ci.js",
                }
            ),
            **CFG,
        }
    )
    assert read_cfg(found)


def test_a_chain_through_a_script_that_is_not_there_still_reads() -> None:
    found = full(
        {
            "package.json": pkg(
                {
                    "test": "npm run gone && npm --silent run x && jest",
                    "ci": "npm test -- -c jest.ci.js",
                }
            ),
            **CFG,
        }
    )
    assert read_cfg(found)


def test_a_chain_of_scripts_that_loops_reads_nothing_more() -> None:
    found = full({"package.json": pkg({"a": "npm run b", "b": "npm run a", "ci": "yarn a -c x"})})
    assert nothing(found)


def test_a_chain_of_scripts_past_the_cap_blocks() -> None:
    chain = {f"s{i}": f"npm run s{i + 1}" for i in range(8)}
    found = full({"package.json": pkg({**chain, "s8": "jest", "ci": "npm run s0 -- -c x.js"})})
    assert blocked(found)


@pytest.mark.parametrize("wrapper", ["my-scripts test", "./scripts/test.sh", "make test"])
def test_a_flag_passed_to_a_test_script_with_no_runner_word_blocks(wrapper: str) -> None:
    found = full({"package.json": pkg({"test": wrapper, "ci": "npm test -- -c jest.ci.js"})})
    assert blocked(found)


def test_a_flag_passed_to_another_tools_script_reads_nothing() -> None:
    assert nothing(full({"package.json": pkg({"lint": "eslint .", "ci": "yarn lint -c x.js"})}))


@pytest.mark.parametrize(
    "script",
    [
        "yarn eslint -c .eslintrc.js .",  # another package's binary
        "npm --config x.json run build",  # npm's own option, nothing passed on
        "pnpm exec --config",  # nothing to run
        "sh ./scripts/e2e.sh -c x.js",  # a shell runs a file, not a command string
        "bash -e --config",  # options only
        "mytool run -- ./build.sh -c x.js",  # runs a file after `--`
        "pnpm exec CI=1 --config",  # only a variable to run
        "jest --ci # use -c gone.js on CI",  # a comment
        "bun test -c gone.toml",  # bun's own test runner, not the `test` script
    ],
)
def test_package_manager_and_shell_forms_that_pass_no_runner_option_read_nothing(
    script: str,
) -> None:
    assert nothing(full({"package.json": pkg({"test": "jest", "lint": script})}))


@pytest.mark.parametrize(
    "script",
    [
        "cd e2e && jest -c jest.ci.js",
        "(cd e2e; npm test -- -c jest.ci.js)",
        "pushd e2e && vitest -c jest.ci.js",
        "yarn workspace web jest -c jest.ci.js",
        "pnpm --filter web exec jest -c jest.ci.js",
        "npm exec -w web -- jest -c jest.ci.js",
    ],
)
def test_a_runner_started_in_another_directory_blocks(script: str) -> None:
    assert blocked(scripts(ci=script))


@pytest.mark.parametrize(
    "script", ["cd docs && eslint -c .eslintrc.js .", "cd e2e && jest", "cd e2e && npm test"]
)
def test_a_command_after_cd_without_a_runner_flag_does_not_block(script: str) -> None:
    assert nothing(scripts(ci=script))


# ---------------------------------------------------------------- monorepo tools (M6)


@pytest.mark.parametrize(
    "script",
    [
        "turbo run test -- --config jest.ci.js",
        "lerna run test -- -c jest.ci.js",
        "nx run-many -t test -- --config=jest.ci.js",
    ],
)
def test_a_flag_a_monorepo_tool_passes_on_blocks(script: str) -> None:
    assert blocked(scripts(ci=script))


@pytest.mark.parametrize(
    "script", ["nx test web -c ci", "nx run web:test --configuration=ci", "turbo run build"]
)
def test_a_monorepo_tools_own_options_read_nothing(script: str) -> None:
    assert nothing(scripts(ci=script))


# ---------------------------------------------------------------- another tool's flags


@pytest.mark.parametrize(
    "script",
    [
        "eslint --plugin jest -c .eslintrc.js .",
        "some-tool jest -c jest.ci.js",
    ],
)
def test_a_runner_named_as_another_commands_argument_blocks(script: str) -> None:
    # the flag may be the runner's (an unknown wrapper) or the tool's: it cannot be placed
    assert blocked(full({"package.json": pkg({"ci": script}), ".eslintrc.js": "", **CFG}))


@pytest.mark.parametrize(
    "script", ["eslint -c .eslintrc.js .", "prettier -c .", "npx eslint -c .eslintrc.js ."]
)
def test_another_tools_config_flag_reads_nothing(script: str) -> None:
    assert nothing(full({"package.json": pkg({"lint": script}), ".eslintrc.js": ""}))


# ---------------------------------------------------------------- command-line setup options (N8)


@pytest.mark.parametrize(
    ("script", "files"),
    [
        ("jest --setupFilesAfterEnv ./tools/test-env.js", {"tools/test-env.js"}),
        ("jest --setupFiles tools/a.js tools/b.js", {"tools/a.js", "tools/b.js"}),
        ("jest --setupFiles=tools/a.js tools/b.js", {"tools/a.js"}),  # b: a test path
        ("jest --globalSetup ./tools/gs.js --ci", {"tools/gs.js"}),
        ("jest --globalSetup ./tools/gs.js tools/a.js", {"tools/gs.js"}),  # a: a test path
        ("jest --testEnvironment ./tools/env.js", {"tools/env.js"}),
        ("jest --env=./tools/env.js", {"tools/env.js"}),
        ("jest --testSequencer ./tools/seq.js", {"tools/seq.js"}),
        ("vitest --setupFiles ./tools/a.js", {"tools/a.js"}),
        ("vitest --environment ./tools/env.js", {"tools/env.js"}),
        ("vitest --globalSetup=./tools/gs.js", {"tools/gs.js"}),
        ("cross-env CI=1 npm test -- --setupFiles ./tools/a.js", {"tools/a.js"}),
    ],
)
def test_command_line_setup_options_name_setup_files(script: str, files: set[str]) -> None:
    tree = {
        "package.json": pkg({"test": "jest", "ci": script}),
        **{f"tools/{n}": "" for n in ("test-env.js", "a.js", "b.js", "gs.js", "env.js", "seq.js")},
    }
    found = full(tree)
    assert (found.files, blocking(found)) == (files, [])


@pytest.mark.parametrize("script", ["jest --env jsdom", "vitest --environment happy-dom"])
def test_a_command_line_environment_named_as_a_package_is_silent(script: str) -> None:
    assert nothing(full({"package.json": pkg({"test": script})}))


def test_a_missing_command_line_setup_file_blocks_and_is_never_waived() -> None:
    tree = DictTree(COMMIT, {"package.json": pkg({"test": "jest --globalSetup ./gone.js"})})
    assert blocking(setup_files(tree)) == [(ScanIssue.MISSING, "package.json", "--globalSetup")]
    document = {"configs": [{"rootDir": "/workspace"}], "globalConfig": {}, "version": "29.7.0"}
    resolved = parse_jest_show_config(
        json.dumps(document), frozenset(), command="npm test", exit_code=0
    )
    build = build_classifier(tree, resolved=resolved, test_cmd="npm test")
    assert [w.key for w in build.blocking] == ["--globalSetup"]


@pytest.mark.parametrize(
    ("script", "key"),
    [
        ("jest -c jest.ci.js --rootDir packages/a", "--rootDir"),
        ("jest --rootDir=packages/a", "--rootDir"),
        ("vitest --root packages/a", "--root"),
        ("vitest -r packages/a", "--root"),
        ("jest --setupFiles $SETUP", "--setupFiles"),
    ],
)
def test_a_command_line_option_the_scan_cannot_apply_blocks(script: str, key: str) -> None:
    assert blocked(scripts(ci=script), key)


# ---------------------------------------------------------------- vite exports (N5)


@pytest.mark.parametrize(
    "export",
    [
        "import base from './vite.shared';\nexport default mergeConfig(base, { plugins: [] });",
        "import base from './vite.shared';\nexport default { ...base, plugins: [] };",
        "import base from './vite.shared';\nexport default base;",
        "import base from './vite.shared';\nexport default defineConfig(base);",
        "module.exports = require('./vite.shared');",
        "export default defineConfig(async () => {\n  const x = await load();\n  return x;\n});",
        "import base from './vite.shared';\nexport default defineConfig(() => ({ ...base }));",
        "const a = b;\nconst b = a;\nexport default a;",  # a cycle
        "export default defineConfig(() => { load(); });",  # returns nothing it shows
    ],
)
def test_a_vite_config_exported_from_elsewhere_blocks(export: str) -> None:
    found = full(
        {
            "vite.config.ts": export,
            "vite.shared.ts": "export default { test: { setupFiles: ['./src/env.ts'] } };",
        }
    )
    assert blocking(found) == [(ScanIssue.UNREAD_MENTION, "vite.config.ts", "test")]


@pytest.mark.parametrize(
    "export",
    [
        "export default { plugins: [] };",
        "export default defineConfig({ plugins: [] });",
        "const config = { plugins: [] };\nexport default config;",
        "const config = defineConfig({ plugins: [] });\nexport default config;",
        "export default defineConfig(({ mode }) => ({ plugins: [] }));",
        (
            "export default defineConfig(({ mode }) => {\n"
            "  const extra = () => { return load(); };\n"
            "  if (mode === 'x') return { plugins: [] };\n"
            "  return { plugins: [extra] };\n"
            "});"
        ),
        "export default defineConfig({ plugins: [] }) satisfies UserConfig;",
        "module.exports = { plugins: [] };",
    ],
)
def test_a_vite_config_written_in_place_does_not_block(export: str) -> None:
    assert blocking(full({"vite.config.ts": export})) == []


def test_a_vitest_config_built_from_an_import_is_followed_not_blocked() -> None:
    found = full(
        {
            "vitest.config.ts": (
                "import base from './vite.config';\n"
                "export default mergeConfig(base, defineConfig({ test: {} }));"
            ),
            "vite.config.ts": "export default { test: { setupFiles: ['./s.ts'] } };",
            "s.ts": "",
        }
    )
    assert (found.files, blocking(found)) == ({"s.ts"}, [])


# ---------------------------------------------------------------- projects built in place (N6)


def test_a_project_pushed_onto_projects_is_read() -> None:
    found = full(
        {
            "jest.config.js": (
                "const config = { projects: ['<rootDir>/packages/a'] };\n"
                "if (process.env.E2E) config.projects.push('<rootDir>/e2e/jest.e2e.cfg.js');\n"
                "module.exports = config;"
            ),
            "packages/a/x.js": "",
            "e2e/jest.e2e.cfg.js": "module.exports = { setupFiles: ['./e2e-env.js'] };",
            "e2e/e2e-env.js": "",
        }
    )
    assert (found.configs, found.files) == ({"e2e/jest.e2e.cfg.js"}, {"e2e/e2e-env.js"})
    assert blocking(found) == []


def test_a_vitest_project_pushed_onto_test_projects_is_read() -> None:
    found = full(
        {
            "vitest.config.ts": (
                "const config = { test: { projects: [] } };\n"
                "config.test.projects.push('e2e/vt.e2e.ts');\n"
                "export default config;"
            ),
            "e2e/vt.e2e.ts": "export default { test: { setupFiles: ['./s.ts'] } };",
            "e2e/s.ts": "",
        }
    )
    assert (found.configs, found.files, blocking(found)) == ({"e2e/vt.e2e.ts"}, {"e2e/s.ts"}, [])


@pytest.mark.parametrize(
    "use",
    ["delete config['projects'];", "const n = config.projects.length;", "config.workspace = w();"],
)
def test_a_use_of_projects_that_cannot_be_read_blocks(use: str) -> None:
    found = full(
        {"jest.config.js": f"const config = {{ projects: [] }};\n{use}\nmodule.exports = config;"}
    )
    assert [w.blocking for w in found.warnings] == [True]
    assert next(w.key for w in found.warnings) in ("projects", "workspace")


@pytest.mark.parametrize("name", ["vite.config.ts", "vitest.config.ts", "vitest.unit.config.ts"])
def test_a_vite_plugins_projects_option_is_not_vitests(name: str) -> None:
    found = full(
        {
            name: (
                "import tsconfigPaths from 'vite-tsconfig-paths';\n"
                "export default { plugins: [tsconfigPaths({ projects: ['./tsconfig.json',"
                " './apps/gone/tsconfig.json'] })], test: { setupFiles: ['./s.ts'] } };"
            ),
            "tsconfig.json": '{\n  // comments are allowed here\n  "compilerOptions": {}\n}',
            "s.ts": "",
        }
    )
    assert (found.configs, found.files, found.warnings) == (frozenset(), {"s.ts"}, ())


def test_a_vitest_config_named_by_a_script_is_known_by_its_imports() -> None:
    found = full(
        {
            "package.json": pkg({"test": "vitest -c tools/unit.cfg.ts"}),
            "tools/unit.cfg.ts": (
                "import { defineConfig } from 'vitest/config';\n"
                "import tsconfigPaths from 'vite-tsconfig-paths';\n"
                "export default defineConfig({ plugins: [tsconfigPaths({ projects: ['./gone'] })],"
                " test: { setupFiles: ['./s.ts'] } });"
            ),
            "tools/s.ts": "",
        }
    )
    assert (found.configs, found.files, found.warnings) == (
        {"tools/unit.cfg.ts"},
        {"tools/s.ts"},
        (),
    )


def test_a_tsconfig_named_as_a_jest_project_is_never_read_as_a_config() -> None:
    found = full(
        {
            "jest.config.js": "module.exports = { projects: ['<rootDir>/tsconfig.json'] };",
            "tsconfig.json": "{ /* not JSON */ }",
        }
    )
    assert (found.configs, found.warnings) == (frozenset(), ())


# ---------------------------------------------------------------- second review (P2-15g)


@pytest.mark.parametrize(
    "script",
    [
        "yarn cross-env NODE_ENV=test jest --config jest.ci.js",
        "yarn node --experimental-vm-modules node_modules/jest/bin/jest.js -c jest.ci.js",
        'yarn concurrently "jest -c jest.ci.js" "tsc -w"',
        "pnpm exec cross-env CI=1 jest -c jest.ci.js",
        "pnpm exec cross-env CI=1 npm test -- -c jest.ci.js",
        "bun run test -c jest.ci.js",
        "bun x jest -c jest.ci.js",
    ],
)
def test_a_package_managers_binary_is_read_as_a_command(script: str) -> None:
    assert read_cfg(scripts(ci=script))


@pytest.mark.parametrize(
    "script",
    [
        "jest --maxWorkers=$(nproc) -c jest.ci.js",
        "jest --maxWorkers=$(( $(nproc) - 1 )) -c jest.ci.js",
        "jest --maxWorkers=$(nproc) --setupFilesAfterEnv ./ci-env.js -c jest.ci.js",
        "jest 2>&1 -c jest.ci.js",
        "jest < /dev/null -c jest.ci.js",
        "start-server-and-test start http://localhost:3000/#/ 'jest -c jest.ci.js'",
        "jest -c jest.ci.js # the CI config",
    ],
)
def test_substitutions_redirections_and_hashes_do_not_split_a_command(script: str) -> None:
    assert read_cfg(scripts(ci=script))


@pytest.mark.parametrize(
    "script",
    [
        "bash -lc 'jest -c jest.ci.js'",
        "bash -e -c 'jest -c jest.ci.js'",
        "sh -euc 'jest -c jest.ci.js'",
        "bash --login -c 'jest -c jest.ci.js'",
    ],
)
def test_a_shells_command_option_in_a_cluster_is_read(script: str) -> None:
    assert read_cfg(scripts(ci=script))


@pytest.mark.parametrize(
    "script",
    [
        "dotenvx run -f .env.ci -- npm test -- -c jest.ci.js",
        "doppler run -- npm test -- -c jest.ci.js",
        "op run --env-file=.env -- jest -c jest.ci.js",
        'npx -y concurrently "jest -c jest.ci.js" "tsc -w"',
        'npx -y concurrently "jest -c jest.ci.js" tsc',
        'concurrently "npm:test:jest -- -c jest.ci.js"',
    ],
)
def test_a_command_given_to_another_program_is_read(script: str) -> None:
    found = full({"package.json": pkg({"test:jest": "jest", "test": "jest", "ci": script}), **CFG})
    assert read_cfg(found)


@pytest.mark.parametrize(
    "called",
    ["yarn workspace web jest", "cd e2e && jest", "pnpm --filter web test", "turbo run test"],
)
def test_options_passed_to_a_script_that_moves_block(called: str) -> None:
    found = full(
        {
            "package.json": pkg({"test": called, "ci": "yarn test --setupFilesAfterEnv ./s.ts"}),
            "s.ts": "",
        }
    )
    assert blocked(found, "--setupFilesAfterEnv")


@pytest.mark.parametrize(
    "scripts_",
    [
        {"test:e2e": "playwright test", "ci": "npm run test:e2e -- -c pw.ci.ts"},
        {"e2e": "cypress run", "ci": "yarn e2e --config baseUrl=http://x"},
        {"test": "ng test", "ci": "npm test -- --no-watch -c ci"},
        {"e2e:test": "detox test", "ci": "yarn e2e:test -c ios.sim.release"},
        {"test": "cd e2e && playwright test", "ci": "npm test -- -c pw.ci.ts"},
        {"test": "bun test", "ci": "bun test -c x.toml"},
    ],
)
def test_options_passed_to_another_test_tools_script_read_nothing(scripts_: dict[str, str]) -> None:
    assert nothing(full({"package.json": pkg(scripts_)}))


@pytest.mark.parametrize(
    "wrapper", ["react-scripts", "craco", "kcd-scripts", "react-app-rewired", "tsdx"]
)
def test_a_known_jest_wrapper_is_read_as_jest(wrapper: str) -> None:
    assert read_cfg(full({"package.json": pkg({"test": f"{wrapper} test -c jest.ci.js"}), **CFG}))
    called = {"test": f"{wrapper} test --watchAll=false", "ci": "npm test -- -c jest.ci.js"}
    assert read_cfg(full({"package.json": pkg(called), **CFG}))


@pytest.mark.parametrize("script", ["jest --rootDir .", "jest --rootDir=./", "vitest --root ."])
def test_a_root_option_naming_the_package_itself_does_not_block(script: str) -> None:
    assert nothing(full({"package.json": pkg({"test": script})}))


def test_a_preset_on_the_command_line_is_read_like_a_preset() -> None:
    found = full(
        {
            "package.json": pkg({"test": "jest --preset ./config/base-preset.js"}),
            "config/base-preset.js": "module.exports = { setupFiles: ['<rootDir>/s.js'] };",
            "s.js": "",
        }
    )
    assert (found.configs, found.files, blocking(found)) == (
        {"config/base-preset.js"},
        {"s.js"},
        [],
    )
    assert nothing(full({"package.json": pkg({"test": "jest --preset ts-jest"})}))


def test_more_command_line_code_loading_options_are_read_or_block() -> None:
    found = full(
        {
            "package.json": pkg({"test": "jest --snapshotSerializers ./tools/ser.js"}),
            "tools/ser.js": "",
        }
    )
    assert (found.files, blocking(found)) == ({"tools/ser.js"}, [])
    for flag in ("--transform", "--moduleNameMapper", "--haste"):
        script = f'jest {flag} \'{{"x": "./t.js"}}\''
        assert blocked(full({"package.json": pkg({"test": script})}), flag)


def test_a_block_names_the_option_that_could_not_be_placed() -> None:
    found = full({"package.json": pkg({"test": "cd e2e && jest --env ./e2e/env.js"})})
    assert blocked(found, "--testEnvironment")


# ---------------------------------------------------------------- vitest projects and vite exports


@pytest.mark.parametrize(
    "config",
    [
        "const testConfig = { projects: ['./unit.vitest.ts'] };\n"
        "export default defineConfig({ test: testConfig });",
        "const test = { projects: ['./unit.vitest.ts'] };\nexport default defineConfig({ test });",
        "const config = defineConfig({ test: {} });\n"
        "config.test!.projects = ['./unit.vitest.ts'];\nexport default config;",
        "const config = defineConfig({ test: {} });\n"
        "config['test'].projects = ['./unit.vitest.ts'];\nexport default config;",
    ],
)
def test_vitest_projects_reached_from_test_through_a_name_are_read(config: str) -> None:
    found = full(
        {
            "vitest.config.ts": "import { defineConfig } from 'vitest/config';\n" + config,
            "unit.vitest.ts": "export default { test: { setupFiles: ['./s.ts'] } };",
            "s.ts": "",
        }
    )
    assert (found.configs, found.files, blocking(found)) == ({"unit.vitest.ts"}, {"s.ts"}, [])


@pytest.mark.parametrize(
    "config",
    [
        "import test from './vitest.shared';\nexport default defineConfig({ plugins: [], test });",
        "import base from './vite.base';\nconst config = mergeConfig(base, { plugins: [] });\n"
        "const helper = 1;\nexport { helper, config as default };",
        "export default defineConfig(Object.assign({}, { plugins: [] }));",
        "import shared from './vite.base';\nconst config = { plugins: [] };\n"
        "Object.assign(config, shared);\nexport default defineConfig(config);",
        "import base from './vite.base';\nmodule.exports.default = base;",
        "const config = { plugins: [] };\nexport { config as default } from './vite.base';",
        "export * from './vite.base';",
        "export * as default from './vite.base';",
    ],
)
def test_more_vite_exports_built_elsewhere_block(config: str) -> None:
    found = full({"vite.config.ts": config})
    assert blocking(found) == [(ScanIssue.UNREAD_MENTION, "vite.config.ts", "test")]


@pytest.mark.parametrize(
    "config",
    [
        "const test = { setupFiles: ['./s.ts'] };\nexport default defineConfig({ test });",
        "const t = { setupFiles: ['./s.ts'] };\nexport default defineConfig({ test: t });",
        "const dev = { test: { setupFiles: ['./s.ts'] } };\nconst prod = { plugins: [] };\n"
        "export default defineConfig(({ command }) => command === 'serve' ? dev : prod);",
        "import * as vite from 'vite';\n"
        "export default vite.defineConfig({ test: { setupFiles: ['./s.ts'] } });",
        "const config = { test: { setupFiles: ['./s.ts'] } };\n"
        "export default defineConfig(config);",
        "const config = { test: { setupFiles: ['./s.ts'] } };\nexport { config as default };",
        "module.exports.default = { test: { setupFiles: ['./s.ts'] } };",
        "export * from './vite.helpers';\n"
        "export default defineConfig({ test: { setupFiles: ['./s.ts'] } });",
    ],
)
def test_more_vite_exports_written_in_this_file_are_read(config: str) -> None:
    found = full({"vite.config.ts": config, "s.ts": ""})
    assert (found.files, blocking(found)) == ({"s.ts"}, [])


def test_a_vitest_project_config_extends_its_base_through_define_project() -> None:
    found = full(
        {
            "vitest.unit.config.ts": (
                "import { defineProject } from 'vitest/config';\n"
                "export default defineProject({ extends: './vitest.base.ts', test: {} });"
            ),
            "vitest.base.ts": "export default { test: { setupFiles: ['./s.ts'] } };",
            "s.ts": "",
        }
    )
    assert (found.configs, found.files, blocking(found)) == ({"vitest.base.ts"}, {"s.ts"}, [])


# ---------------------------------------------------------------- third review (P2-15g)


@pytest.mark.parametrize(
    "script",
    [
        "jest -t '#smoke' -c jest.ci.js",
        "jest -t '&&' -c jest.ci.js",
        "jest -t '>' -c jest.ci.js",
        'jest -t "a;b|c" -c jest.ci.js',
        r"jest -t a\;b -c jest.ci.js",
        "jest --maxWorkers=$(node -e \"console.log(require('os').cpus().length)\") -c jest.ci.js",
        "jest --maxWorkers=`nproc` -c jest.ci.js",
        "jest &>out.log -c jest.ci.js",
    ],
)
def test_quoted_and_substituted_shell_syntax_does_not_split_a_command(script: str) -> None:
    assert read_cfg(scripts(ci=script))


@pytest.mark.parametrize("script", ["jest -c $(pick", "jest -c `pick", "jest -c 'open"])
def test_unbalanced_shell_syntax_around_an_option_blocks(script: str) -> None:
    assert blocked(scripts(ci=script))


@pytest.mark.parametrize(
    ("script", "key"),
    [
        ("my-wrapper jest -c jest.ci.js -- npm run x", "--config"),
        ("my-wrapper --opt react-scripts test --setupFiles ./s.js", "--setupFiles"),
        ("my-wrapper vitest --root packages/a", "--root"),
    ],
)
def test_a_runner_option_no_rule_placed_blocks(script: str, key: str) -> None:
    assert blocked(scripts(ci=script), key)


@pytest.mark.parametrize(
    "script",
    [
        "c8 --all craco test -c jest.ci.js",
        "npx -y react-scripts test -c jest.ci.js",
        'npx -y concurrently "npm:test -- -c jest.ci.js"',
        "bash -o pipefail -c 'jest -c jest.ci.js | tee out.txt'",
        "bash -O extglob -c 'jest -c jest.ci.js'",
        "bash -c -- 'jest -c jest.ci.js'",
        "bun --bun jest -c jest.ci.js",
    ],
)
def test_more_wrapper_and_shell_forms_are_read(script: str) -> None:
    assert read_cfg(scripts(ci=script))


@pytest.mark.parametrize(
    "called",
    [
        "yarn craco test",
        "pnpm exec react-scripts test",
        "playwright test && yarn react-scripts test",
        "npx -y kcd-scripts test",
    ],
)
def test_a_chain_into_a_jest_wrapper_reaches_jest(called: str) -> None:
    found = full({"package.json": pkg({"unit": called, "ci": "yarn unit -c jest.ci.js"}), **CFG})
    assert read_cfg(found)


@pytest.mark.parametrize(
    "called",
    ["playwright test && yarn workspace web test", "cypress run && cd e2e && npm test"],
)
def test_a_chain_that_moves_to_a_runner_blocks_even_beside_another_tool(called: str) -> None:
    found = full({"package.json": pkg({"test": called, "ci": "yarn test -c jest.ci.js"}), **CFG})
    assert blocked(found)


def test_a_colon_script_of_another_workspace_passed_an_option_blocks() -> None:
    assert blocked(full({"package.json": pkg({"ci": "yarn test:unit -c jest.ci.js"}), **CFG}))


@pytest.mark.parametrize(
    "script",
    ["pnpm -r exec eslint -c .eslintrc.cjs .", "pnpm --filter web exec prettier -c ."],
)
def test_another_tool_run_in_other_packages_reads_nothing(script: str) -> None:
    assert nothing(full({"package.json": pkg({"lint": script})}))


def test_vitest_projects_from_a_helper_call_under_test_are_read() -> None:
    found = full(
        {
            "vitest.config.ts": (
                "import { defineConfig } from 'vitest/config';\n"
                "import { withDefaults } from 'some-pkg';\n"
                "const t = withDefaults({ projects: ['packages/a/unit.vitest.ts'] });\n"
                "export default defineConfig({ test: t });"
            ),
            "packages/a/unit.vitest.ts": "export default { test: { setupFiles: ['./s.ts'] } };",
            "packages/a/s.ts": "",
        }
    )
    assert "packages/a/unit.vitest.ts" in found.configs
    assert found.files == {"packages/a/s.ts"}


@pytest.mark.parametrize(
    "config",
    [
        "export { default } from './config/vite.base';",
        "export * from './config/vite.base';",
        "export { base as default } from './config/vite.base';",
        "export const helper = 1;",  # no default export the scan can find
        "import merge from 'lodash/merge';\nconst config = { plugins: [] };\n"
        "merge(config, shared);\nexport default config;",
        "const config = { plugins: [] };\nfunction apply(c) { c.test = shared; }\n"
        "apply(config);\nexport default config;",
    ],
)
def test_vite_exports_from_another_module_or_changed_by_a_call_block(config: str) -> None:
    assert blocking(full({"vite.config.ts": config})) == [
        (ScanIssue.UNREAD_MENTION, "vite.config.ts", "test")
    ]


@pytest.mark.parametrize(
    "script", ["lerna exec jest -c jest.ci.js", "turbo jest --setupFiles ./s.js", "sh jest -c x"]
)
def test_the_safety_net_blocks_a_runner_option_no_rule_reads(script: str) -> None:
    found = scripts(ci=script)
    assert [(w.kind, w.blocking) for w in found.warnings] == [(ScanIssue.UNREAD_VALUE, True)]
    assert "could not place" in found.warnings[0].message


@pytest.mark.parametrize(
    "called",
    [
        'npx -y concurrently "jest --ci"',
        "sh -c 'jest --ci'",
        'concurrently "npm:jest:run"',
        'concurrently "jest --ci" tsc',
        "bun --bun jest",
        "my-wrapper run -- jest",
    ],
)
def test_a_chain_follows_every_command_form(called: str) -> None:
    found = full(
        {
            "package.json": pkg(
                {"unit": called, "jest:run": "jest", "ci": "npm run unit -- -c jest.ci.js"}
            ),
            **CFG,
        }
    )
    assert read_cfg(found)


def test_a_chain_into_bun_test_reads_nothing() -> None:
    found = full({"package.json": pkg({"e2e": "bun test", "ci": "npm run e2e -- -c x.toml"})})
    assert nothing(found)


def test_a_chain_into_a_shell_script_named_like_a_test_blocks() -> None:
    found = full({"package.json": pkg({"e2e": "sh ./run.sh", "ci": "npm run e2e -- -c x.js"})})
    assert blocked(found)


def test_a_chain_into_a_script_whose_syntax_does_not_close_blocks() -> None:
    found = full({"package.json": pkg({"test": "jest 'x", "ci": "npm test -- -c jest.ci.js"})})
    assert blocked(found)


@pytest.mark.parametrize(
    ("script", "reads"),
    [
        (r"jest --maxWorkers=$(echo \)) -c jest.ci.js", True),
        ("jest --maxWorkers=$(echo 'x) -c jest.ci.js", False),
    ],
)
def test_a_substitution_is_closed_the_way_the_shell_closes_it(script: str, reads: bool) -> None:
    found = scripts(ci=script)
    assert read_cfg(found) if reads else blocked(found)


def test_a_setup_list_changed_in_place_by_object_assign_blocks() -> None:
    config = (
        "const setup = ['./a.js'];\nObject.assign(setup, require('./more'));\n"
        "module.exports = { setupFiles: setup };"
    )
    found = full({"jest.config.js": config, "a.js": "", "more.js": "module.exports = [];"})
    assert ScanIssue.UNREAD_VALUE in [kind for kind, _, _ in blocking(found)]


def test_another_package_running_a_package_manager_with_options_blocks() -> None:
    found = full({"package.json": pkg({"ci": "pnpm -r exec npm test -- --config x.js"})})
    assert blocked(found)


def test_redirections_and_their_targets_are_not_values() -> None:
    # files named like the descriptor and the targets exist, so taking them as values shows
    script = "jest --setupFiles ./s.js 2>err.js >out.js"
    tree = {"package.json": pkg({"test": script}), "s.js": "", "2": "", "err.js": "", "out.js": ""}
    found = full(tree)
    assert (found.files, blocking(found)) == ({"s.js"}, [])


def test_options_passed_to_a_script_that_runs_a_monorepo_tool_block() -> None:
    found = scripts(unit="turbo run test", ci="npm run unit -- -c jest.ci.js")
    assert blocked(found)


def test_a_chain_follows_the_command_after_a_double_dash() -> None:
    found = scripts(
        inner="jest", unit="doppler run -- npm run inner", ci="npm run unit -- -c jest.ci.js"
    )
    assert read_cfg(found)


def test_a_substitution_is_one_word_whatever_it_holds() -> None:
    from mpilot.policy.test_scan import _commands

    assert _commands("jest $(a; b) -c `c d` x") == [["jest", "$SUBST", "-c", "$SUBST", "x"]]


# ---------------------------------------------------------------- fourth review (P2-15g)


@pytest.mark.parametrize(
    "script",
    [
        "bash -eo pipefail -c 'jest -c jest.ci.js | tee out.txt'",
        "bash -euo pipefail -c 'jest -c jest.ci.js'",
        "bash -eco pipefail 'jest -c jest.ci.js'",
    ],
)
def test_a_shell_option_cluster_ending_in_a_value_option_skips_the_value(script: str) -> None:
    assert read_cfg(scripts(ci=script))


def test_a_shell_option_cluster_without_a_value_option_runs_a_file() -> None:
    assert nothing(full({"package.json": pkg({"ci": "bash -e run.sh -c x.js"})}))


@pytest.mark.parametrize(
    "script", ["jest --ci \\\n  -c jest.ci.js", "jest --ci \\\r\n -c jest.ci.js"]
)
def test_a_backslash_at_the_end_of_a_line_joins_the_next(script: str) -> None:
    assert read_cfg(scripts(ci=script))


@pytest.mark.parametrize(
    ("script", "setup"),
    [
        ("jest --setup-files-after-env ./s.js", "s.js"),
        ("jest --setup-files=./s.js", "s.js"),
        ("jest --global-setup ./s.js", "s.js"),
        ("jest --test-environment ./s.js", "s.js"),
        ("vitest run --setup-files ./s.js", "s.js"),
        ("vitest run --global-setup=./s.js", "s.js"),
    ],
)
def test_runner_options_in_kebab_case_are_read(script: str, setup: str) -> None:
    found = full({"package.json": pkg({"test": script}), "s.js": ""})
    assert (found.files, blocking(found)) == ({setup}, [])


def test_a_kebab_case_root_option_blocks() -> None:
    found = full({"package.json": pkg({"test": "jest --root-dir packages/a"})})
    assert blocked(found, "--rootDir")


WEB = {
    "packages/web/jest.ci.js": "module.exports = { setupFiles: ['./web-setup.js'] };",
    "packages/web/web-setup.js": "",
}


@pytest.mark.parametrize(
    "script",
    [
        "npx -w packages/web jest -c jest.ci.js",
        "npx --workspace=packages/web jest -c jest.ci.js",
        "npx --workspace packages/web jest -c jest.ci.js",
        "npx --prefix packages/web jest -c jest.ci.js",
        "env -C packages/web jest -c jest.ci.js",
        "env --chdir=packages/web jest -c jest.ci.js",
        "cross-env CI=1 env -C packages/web jest -c jest.ci.js",
        "doppler run -- npx -w packages/web jest -c jest.ci.js",
        "concurrently 'env -C packages/web jest -c jest.ci.js'",
    ],
)
def test_a_wrapper_that_changes_directory_blocks_a_runner_option(script: str) -> None:
    found = full({"package.json": pkg({"test": "jest", "ci": script}), **CFG, **WEB})
    assert blocked(found)


def test_a_wrapper_that_changes_directory_reads_nothing_for_another_tool() -> None:
    found = full({"package.json": pkg({"lint": "env -C packages/web eslint -c x.js"})})
    assert nothing(found)


def test_a_chain_into_a_wrapper_that_changes_directory_blocks() -> None:
    found = scripts(unit="npx -w packages/web jest", ci="npm run unit -- -c jest.ci.js")
    assert blocked(found)


def test_a_moved_command_given_no_runner_option_reads_nothing() -> None:
    # doppler's own `-c` (its config) is before `--`; the moved command gets no option
    script = "doppler run -c ci -- env -C packages/web npm run build"
    assert nothing(full({"package.json": pkg({"build": "tsc", "ci": script})}))


# ---------------------------------------------------------------- final review (P2-15g)


@pytest.mark.parametrize(
    "script",
    [
        "bash -oc pipefail 'jest -c jest.ci.js'",
        "bash -c -o pipefail 'jest -c jest.ci.js'",
        "bash -Oc extglob 'jest -c jest.ci.js'",
        "bash -c -- 'jest -c jest.ci.js'",
        "bash --rcfile ./ci.rc -c 'jest -c jest.ci.js'",
        "bash --init-file=./ci.rc -c 'jest -c jest.ci.js'",
    ],
)
def test_the_shell_command_is_the_first_word_past_every_option_and_value(script: str) -> None:
    assert read_cfg(scripts(ci=script))


@pytest.mark.parametrize(
    "script",
    [
        "# run unit tests \\\njest -c jest.ci.js",
        "tsc --noEmit # types \\\njest -c jest.ci.js",
        "echo done\\\\\njest -c jest.ci.js",
        "echo 'a \\\nb' && jest -c jest.ci.js",  # a quote spans lines
    ],
)
def test_a_backslash_joins_lines_only_where_the_shell_joins_them(script: str) -> None:
    assert read_cfg(scripts(ci=script))


def test_a_backslash_newline_inside_a_quoted_command_joins_the_words() -> None:
    assert read_cfg(scripts(ci='sh -c "jest \\\n -c jest.ci.js"'))


def test_a_shell_without_c_runs_a_file_even_one_named_like_a_command() -> None:
    # bash runs a file named "jest -c jest.ci.js"; the words are not a command
    assert nothing(full({"package.json": pkg({"ci": "bash -e 'jest -c jest.ci.js'"}), **CFG}))
