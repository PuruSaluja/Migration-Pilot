"""P2-15i (SPEC §11.2, D2): names resolved through dependency aliases, `NODE_PATH`, tsconfig
`paths` / `baseUrl`, and jest's `moduleDirectories`.

Checked with jest 29.7.0, vitest 3.2, mocha 11.8.0, tsconfig-paths 4 and npm 11 on node 20:

- npm installed `"my-preset": "file:./tools/preset"` as `node_modules/my-preset`, a link to the
  directory, whose own `name` was `@org/real-preset`; jest loaded `preset: 'my-preset'` from it.
  A dependency's key, not its target's `name`, is the name code loads it by.
- with `NODE_PATH=src`, jest found `setupFiles: ['testing/setup']` in `src/` and
  `preset: 'mypreset'` as `src/mypreset/jest-preset.js`, and mocha found
  `require: 'testing/setup'`; vitest did not (it resolves setup files from its root).
- jest did not resolve a setup value through `moduleDirectories` or `modulePaths` (a test's own
  import did go through `moduleDirectories`), nor through tsconfig `paths` or `baseUrl`; vitest
  did not either, even with vite-tsconfig-paths, nor did mocha with tsx.
- with `tsconfig-paths/register` loaded first, mocha's `require` and a jest config's own
  `require` resolved through `paths`, and through `baseUrl` alone; `paths` inherited through
  `extends` resolved from the extending file's `baseUrl`.

So every alias is indexed under its key (a target the scan cannot read blocks, as for any repo
package), and a bare name is also looked up through every `NODE_PATH` the repository sets and
every tsconfig/jsconfig `paths` and `baseUrl`: a file found there counts, a miss is silent (each
tool falls back to installed packages), and a value the scan cannot read blocks.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from typing import Any

import pytest

from mpilot.policy import test_scan
from mpilot.policy.test_scan import ScanIssue, SetupScan, build_classifier, setup_files
from mpilot.testing.doubles import DictTree

COMMIT = "a" * 40


@dataclass(frozen=True)
class OpaqueTree(DictTree):
    """A tree whose `opaque` files the host cannot read as text (binary, or too large)."""

    opaque: frozenset[str] = frozenset()

    def read_text(self, rel_path: str) -> str | None:
        return None if rel_path in self.opaque else super().read_text(rel_path)


def full(files: dict[str, str], *, test_cmd: str | None = None) -> SetupScan:
    return setup_files(DictTree(COMMIT, files), test_cmd=test_cmd)


def blocking(found: SetupScan) -> list[tuple[ScanIssue, str, str | None]]:
    return sorted((w.kind, w.path, w.key) for w in found.warnings if w.blocking)


def manifest(name: str | None = None, **keys: Any) -> str:
    return json.dumps({**({"name": name} if name else {}), **keys})


def tsconfig(**options: Any) -> str:
    extends = options.pop("extends", None)
    return json.dumps({**({"extends": extends} if extends else {}), "compilerOptions": options})


PRESET = {
    "tools/preset/package.json": manifest("@org/real-preset", version="1.0.0"),
    "tools/preset/jest-preset.js": "module.exports = { setupFiles: ['<rootDir>/test/setup.js'] };",
    "test/setup.js": "",
}
PRESET_CONFIG = {"jest.config.js": "module.exports = { preset: 'my-preset' };"}


# ---------------------------------------------------------------- dependency aliases


@pytest.mark.parametrize(
    "spec",
    [
        "file:./tools/preset",
        "file:tools/preset",
        "link:./tools/preset",
        "link:tools/preset/",
        "portal:./tools/preset",
        "./tools/preset",  # npm, yarn and pnpm read it as `file:`
    ],
)
def test_a_dependency_aliased_to_a_repo_directory_loads_under_its_key(spec: str) -> None:
    tree = {
        **PRESET,
        **PRESET_CONFIG,
        "package.json": manifest("root", devDependencies={"my-preset": spec}),
    }
    found = full(tree)
    assert "tools/preset/jest-preset.js" in found.configs
    assert "test/setup.js" in found.files
    assert blocking(found) == []


@pytest.mark.parametrize(
    "field", ["dependencies", "devDependencies", "optionalDependencies", "peerDependencies"]
)
def test_every_dependency_field_counts(field: str) -> None:
    tree = {
        **PRESET,
        **PRESET_CONFIG,
        "package.json": manifest("root", **{field: {"my-preset": "file:./tools/preset"}}),
    }
    assert "tools/preset/jest-preset.js" in full(tree).configs


@pytest.mark.parametrize("spec", ["file:../../tools/preset", "../../tools/preset"])
def test_an_alias_target_is_resolved_from_the_declaring_package(spec: str) -> None:
    tree = {
        **PRESET,
        "package.json": manifest("root", workspaces=["packages/*"]),
        "packages/web/package.json": manifest("web", devDependencies={"my-preset": spec}),
        "packages/web/jest.config.js": "module.exports = { preset: 'my-preset' };",
    }
    found = full(tree)
    assert "tools/preset/jest-preset.js" in found.configs
    assert blocking(found) == []


@pytest.mark.parametrize(
    ("real", "spec"),
    [
        ("@org/real-preset", "workspace:@org/real-preset@*"),
        ("@org/real-preset", "workspace:@org/real-preset@^1.0.0"),
        ("real-preset", "workspace:real-preset@*"),
        ("real-preset", "workspace:./tools/preset"),  # a path after `workspace:`: read broadly
    ],
)
def test_a_workspace_alias_loads_the_package_it_names(real: str, spec: str) -> None:
    tree = {
        **PRESET,
        **PRESET_CONFIG,
        "tools/preset/package.json": manifest(real, version="1.0.0"),
        "package.json": manifest("root", devDependencies={"my-preset": spec}),
    }
    found = full(tree)
    assert "tools/preset/jest-preset.js" in found.configs
    assert blocking(found) == []


def test_a_setup_value_naming_an_alias_without_a_manifest_reads_the_directory_index() -> None:
    tree = {
        "package.json": manifest("root", devDependencies={"my-setup": "link:./tools/setup"}),
        "tools/setup/index.js": "",
        "jest.config.js": "module.exports = { setupFilesAfterEnv: ['my-setup'] };",
    }
    found = full(tree)
    assert "tools/setup/index.js" in found.files
    assert blocking(found) == []


def test_a_config_import_naming_an_alias_is_read_as_a_config_module() -> None:
    tree = {
        "package.json": manifest(
            "root", devDependencies={"@org/jest-base": "file:./config/jest-base"}
        ),
        "config/jest-base/package.json": manifest("jest-base-internal", main="base.js"),
        "config/jest-base/base.js": "module.exports = { setupFiles: ['<rootDir>/test/setup.js'] };",
        "test/setup.js": "",
        "jest.config.js": "module.exports = require('@org/jest-base');",
    }
    found = full(tree)
    assert "config/jest-base/base.js" in found.configs
    assert "test/setup.js" in found.files
    assert blocking(found) == []


def test_a_path_through_node_modules_of_an_alias_reads_the_aliased_file() -> None:
    tree = {
        "package.json": manifest("root", devDependencies={"my-setup": "file:./tools/setup"}),
        "tools/setup/extra.js": "",
        "jest.config.js": (
            "module.exports = { setupFiles: ['<rootDir>/node_modules/my-setup/extra.js'] };"
        ),
    }
    assert "tools/setup/extra.js" in full(tree).files


def test_a_mocha_require_naming_an_alias_reads_it() -> None:
    tree = {
        "package.json": manifest("root", devDependencies={"my-setup": "file:./tools/setup"}),
        "tools/setup/index.js": "",
        ".mocharc.json": json.dumps({"require": ["my-setup"]}),
    }
    assert "tools/setup/index.js" in full(tree).files


def test_an_alias_whose_entry_is_not_in_the_tree_blocks() -> None:
    tree = {
        "package.json": manifest("root", devDependencies={"my-setup": "file:./tools/setup"}),
        "tools/setup/package.json": manifest("internal-setup", main="dist/index.js"),
        "tools/setup/src/index.ts": "",
        "jest.config.js": "module.exports = { setupFiles: ['my-setup'] };",
    }
    found = full(tree)
    assert blocking(found) == [(ScanIssue.WORKSPACE_IMPORT, "jest.config.js", "setupFiles")]
    assert found.workspace_imports == frozenset({"jest.config.js"})


@pytest.mark.parametrize(
    ("spec", "tarball"),
    [
        ("file:./vendor/setup-1.0.0.tgz", "vendor/setup-1.0.0.tgz"),
        ("file:./vendor/setup.tar.gz", "vendor/setup.tar.gz"),
        ("./vendor/setup.tgz", "vendor/setup.tgz"),
    ],
)
def test_an_alias_to_a_packed_tarball_blocks_when_a_config_names_it(
    spec: str, tarball: str
) -> None:
    tree = {
        "package.json": manifest("root", devDependencies={"my-setup": spec}),
        tarball: "",
        "jest.config.js": "module.exports = { setupFiles: ['my-setup'] };",
    }
    found = full(tree)
    assert blocking(found) == [(ScanIssue.WORKSPACE_IMPORT, "jest.config.js", "setupFiles")]
    assert f"packed in {tarball!r}" in next(w.message for w in found.warnings if w.blocking)


def test_an_alias_no_config_names_never_blocks() -> None:
    tree = {
        "package.json": manifest(
            "root", devDependencies={"a": "file:./vendor/a.tgz", "b": "link:./tools/b"}
        ),
        "tools/b/package.json": manifest("b-internal", main="dist/index.js"),
        "jest.config.js": "module.exports = { setupFiles: ['<rootDir>/test/setup.js'] };",
        "test/setup.js": "",
    }
    assert blocking(full(tree)) == []


@pytest.mark.parametrize(
    "spec",
    [
        "file:../outside",
        "file:/opt/setup",
        "link:./node_modules/x",
        "file:./x/node_modules/y",
        "../outside",
        "/opt/setup",
        "~/setup",
    ],
)
def test_an_alias_outside_the_tree_or_into_installed_packages_is_no_repo_code(spec: str) -> None:
    tree = {
        "package.json": manifest("root", devDependencies={"my-setup": spec}),
        "jest.config.js": "module.exports = { setupFiles: ['my-setup'] };",
    }
    found = full(tree)
    assert found.files == frozenset()
    assert blocking(found) == []


@pytest.mark.parametrize(
    "spec",
    [
        "^1.0.0",
        "npm:@org/real-preset@^1",
        "git+https://example.com/x.git",
        "workspace:*",
        "tools/preset",  # GitHub shorthand (`user/repo`) to npm, not a path
    ],
)
def test_a_registry_spec_or_a_same_name_workspace_spec_is_no_alias(spec: str) -> None:
    tree = {
        **PRESET,
        **PRESET_CONFIG,
        "package.json": manifest("root", devDependencies={"my-preset": spec}),
    }
    found = full(tree)
    assert "tools/preset/jest-preset.js" not in found.configs
    assert blocking(found) == []


@pytest.mark.parametrize(
    "keys",
    [
        {"resolutions": {"**/my-env": "portal:./tools/env"}},
        {"resolutions": {"some-lib/my-env": "link:./tools/env"}},
        {"resolutions": {"@scope/lib/**/my-env": "portal:./tools/env"}},
        {"resolutions": {"my-env@1.0.0": "file:./tools/env"}},
        {"overrides": {"my-env": "file:./tools/env"}},
        {"overrides": {"some-lib": {"my-env": "file:./tools/env"}}},
        {"overrides": {"my-env": {".": "file:./tools/env"}}},
        {"pnpm": {"overrides": {"some-lib>my-env": "link:./tools/env"}}},
        {"pnpm": {"overrides": {"my-env@^1": "link:./tools/env"}}},
    ],
)
def test_an_override_to_a_repo_directory_loads_under_the_overridden_name(
    keys: dict[str, Any],
) -> None:
    tree = {
        "package.json": manifest("root", **keys),
        "tools/env/index.js": "",
        "jest.config.js": "module.exports = { testEnvironment: 'my-env' };",
    }
    found = full(tree)
    assert "tools/env/index.js" in found.files
    assert blocking(found) == []


def test_an_alias_declared_in_a_fixture_manifest_is_ignored() -> None:
    tree = {
        "package.json": manifest("root"),
        "tests/fixtures/app/package.json": manifest(
            "app", devDependencies={"my-setup": "file:../../../tools/setup"}
        ),
        "tools/setup/index.js": "",
        "jest.config.js": "module.exports = { setupFiles: ['my-setup'] };",
    }
    assert "tools/setup/index.js" not in full(tree).files


def test_an_alias_naming_the_same_directory_as_its_package_reads_it_once() -> None:
    tree = {
        **PRESET,
        "jest.config.js": "module.exports = { preset: '@org/real-preset' };",
        "package.json": manifest(
            "root", devDependencies={"@org/real-preset": "file:./tools/preset"}
        ),
    }
    found = full(tree)
    assert "tools/preset/jest-preset.js" in found.configs
    assert blocking(found) == []
    packages, _ = test_scan._Packages.read(DictTree(COMMIT, tree), frozenset(tree))
    assert [d for d, _ in packages.by_name["@org/real-preset"]] == ["tools/preset"]


# ---------------------------------------------------------------- NODE_PATH

NODE_PATH_SETUP = {
    "src/testing/setup.js": "",
    "lib/other.js": "",
    "jest.config.js": "module.exports = { setupFiles: ['testing/setup'] };",
}


@pytest.mark.parametrize(
    "script",
    [
        "NODE_PATH=src jest",
        "NODE_PATH=./src jest --ci",
        "cross-env NODE_PATH=src jest",
        "env NODE_PATH=src jest",
        "export NODE_PATH=src && jest",
        'NODE_PATH="src" jest',
        "NODE_PATH='lib:src' jest",
        "sh -c 'NODE_PATH=src jest'",
        "NODE_PATH=$NODE_PATH:src jest",
        "NODE_PATH=${NODE_PATH}:src jest",
        "NODE_PATH=$PWD/src jest",
        "NODE_PATH=${PWD}/src jest",
        "NODE_PATH=$(pwd)/src jest",
        "NODE_PATH=`pwd`/src jest",
        "NODE_PATH=$INIT_CWD/src jest",
    ],
)
def test_a_node_path_a_script_sets_resolves_bare_setup_values(script: str) -> None:
    found = full({**NODE_PATH_SETUP, "package.json": manifest("root", scripts={"test": script})})
    assert "src/testing/setup.js" in found.files
    assert blocking(found) == []


def test_without_a_node_path_the_bare_value_names_a_package() -> None:
    found = full({**NODE_PATH_SETUP, "package.json": manifest("root", scripts={"test": "jest"})})
    assert "src/testing/setup.js" not in found.files
    assert blocking(found) == []


def test_a_node_path_is_resolved_from_the_package_whose_script_sets_it() -> None:
    tree = {
        "package.json": manifest("root", workspaces=["packages/*"]),
        "packages/web/package.json": manifest("web", scripts={"test": "NODE_PATH=src jest"}),
        "packages/web/src/testing/setup.js": "",
        "packages/web/jest.config.js": "module.exports = { setupFiles: ['testing/setup'] };",
    }
    assert "packages/web/src/testing/setup.js" in full(tree).files


@pytest.mark.parametrize(
    "script",
    [
        "NODE_PATH=$SRC jest",
        "NODE_PATH=${SRC_DIR}/x jest",
        "NODE_PATH=$(node -p 1) jest",
        "NODE_PATH=%SRC% jest",
    ],
)
def test_a_node_path_the_scan_cannot_read_blocks(script: str) -> None:
    found = full({**NODE_PATH_SETUP, "package.json": manifest("root", scripts={"test": script})})
    assert blocking(found) == [(ScanIssue.UNREAD_VALUE, "package.json", "NODE_PATH")]


def test_an_absolute_node_path_is_outside_the_tree() -> None:
    script = "NODE_PATH=/opt/lib jest"
    found = full({**NODE_PATH_SETUP, "package.json": manifest("root", scripts={"test": script})})
    assert "src/testing/setup.js" not in found.files
    assert blocking(found) == []


@pytest.mark.parametrize(
    ("name", "text"),
    [
        (".env", "NODE_PATH=src\n"),
        (".env.test", 'export NODE_PATH="src"  # absolute imports\n'),
        (".env.local", "OTHER=1\nNODE_PATH = 'src'\n"),
        (".env", "NODE_PATH=src#absolute imports\n"),
    ],
)
def test_a_node_path_in_an_env_file_counts(name: str, text: str) -> None:
    found = full({**NODE_PATH_SETUP, "package.json": manifest("root"), name: text})
    assert "src/testing/setup.js" in found.files
    assert blocking(found) == []


def test_a_node_path_in_an_env_file_is_resolved_from_its_directory() -> None:
    tree = {
        "package.json": manifest("root"),
        "packages/web/.env": "NODE_PATH=src",
        "packages/web/src/testing/setup.js": "",
        "packages/web/jest.config.js": "module.exports = { setupFiles: ['testing/setup'] };",
    }
    assert "packages/web/src/testing/setup.js" in full(tree).files


def test_an_env_file_node_path_the_scan_cannot_read_blocks() -> None:
    found = full({**NODE_PATH_SETUP, "package.json": manifest("root"), ".env": "NODE_PATH=$X"})
    assert blocking(found) == [(ScanIssue.UNREAD_VALUE, ".env", "NODE_PATH")]


def test_a_preset_by_name_through_node_path_is_read_as_a_config_module() -> None:
    tree = {
        "package.json": manifest("root", scripts={"test": "NODE_PATH=src jest"}),
        "src/mypreset/jest-preset.js": "module.exports = { setupFiles: ['<rootDir>/s.js'] };",
        "s.js": "",
        "jest.config.js": "module.exports = { preset: 'mypreset' };",
    }
    found = full(tree)
    assert "src/mypreset/jest-preset.js" in found.configs
    assert "s.js" in found.files


def test_a_config_import_through_node_path_is_read_as_a_config_module() -> None:
    tree = {
        "package.json": manifest("root", scripts={"test": "NODE_PATH=src jest"}),
        "src/shared/jest-base.js": "module.exports = { setupFiles: ['<rootDir>/s.js'] };",
        "s.js": "",
        "jest.config.js": "module.exports = require('shared/jest-base');",
    }
    found = full(tree)
    assert "src/shared/jest-base.js" in found.configs
    assert "s.js" in found.files


def test_a_mocha_require_through_node_path() -> None:
    tree = {
        "package.json": manifest("root", scripts={"test": "NODE_PATH=src mocha"}),
        "src/testing/setup.js": "",
        ".mocharc.json": json.dumps({"require": ["testing/setup"]}),
    }
    assert "src/testing/setup.js" in full(tree).files


def test_a_node_path_the_judged_test_command_sets_counts() -> None:
    tree = {**NODE_PATH_SETUP, "package.json": manifest("root")}
    command = "NODE_PATH=src npx jest"
    assert "src/testing/setup.js" in full(tree, test_cmd=command).files
    build = build_classifier(DictTree(COMMIT, tree), test_cmd=command)
    assert build.classifier.is_test_file("src/testing/setup.js")
    assert build.blocking == ()


def test_a_test_command_node_path_the_scan_cannot_read_blocks() -> None:
    tree = {**NODE_PATH_SETUP, "package.json": manifest("root")}
    found = full(tree, test_cmd="NODE_PATH=$SRC npx jest")
    assert blocking(found) == [(ScanIssue.UNREAD_VALUE, "", "NODE_PATH")]


@pytest.mark.parametrize("name", ["path", "node:fs", "fs/promises"])
def test_node_builtins_never_resolve_through_node_path_or_base_url(name: str) -> None:
    stem = name.removeprefix("node:")
    tree = {
        "package.json": manifest("root", scripts={"test": "NODE_PATH=src jest"}),
        "tsconfig.json": tsconfig(baseUrl="lib"),
        f"src/{stem}.js": "",
        f"lib/{stem}.js": "",
        "jest.config.js": f"require('{name}'); module.exports = {{}};",
    }
    found = full(tree)
    assert found.configs == frozenset()
    assert blocking(found) == []


# ---------------------------------------------------------------- tsconfig paths and baseUrl

PATHS = tsconfig(baseUrl=".", paths={"@app/*": ["src/*"], "@cfg/*": ["config/*"]})


def test_a_jest_config_import_through_tsconfig_paths_is_read_as_a_config_module() -> None:
    tree = {
        "package.json": manifest("root"),
        "tsconfig.json": PATHS,
        "config/base.js": "module.exports = { setupFiles: ['<rootDir>/test/setup.js'] };",
        "test/setup.js": "",
        "jest.config.js": (
            "require('tsconfig-paths/register');\nmodule.exports = require('@cfg/base');"
        ),
    }
    found = full(tree)
    assert "config/base.js" in found.configs
    assert "test/setup.js" in found.files
    assert blocking(found) == []


def test_a_mocha_require_through_tsconfig_paths() -> None:
    tree = {
        "tsconfig.json": PATHS,
        "src/testing/setup.js": "",
        ".mocharc.json": json.dumps({"require": ["tsconfig-paths/register", "@app/testing/setup"]}),
    }
    assert "src/testing/setup.js" in full(tree).files


@pytest.mark.parametrize("name", ["tsconfig.json", "jsconfig.json", "tsconfig.test.json"])
def test_a_base_url_alone_resolves_bare_names(name: str) -> None:
    tree = {
        name: tsconfig(baseUrl="src"),
        "src/testing/setup.js": "",
        ".mocharc.json": json.dumps({"require": ["tsconfig-paths/register", "testing/setup"]}),
    }
    assert "src/testing/setup.js" in full(tree).files


@pytest.mark.parametrize("extends", ["./tsconfig.base.json", "./tsconfig.base"])
def test_inherited_paths_resolve_from_the_extending_files_base_url(extends: str) -> None:
    tree = {
        "tsconfig.base.json": tsconfig(paths={"@app/*": ["./*"]}),
        "tsconfig.json": tsconfig(extends=extends, baseUrl="lib"),
        "lib/testing/setup.js": "",
        "testing/setup.js": "",
        ".mocharc.json": json.dumps({"require": ["@app/testing/setup"]}),
    }
    found = full(tree)
    # the extender's view (what tsconfig-paths took), and the base file's own view: every match
    assert {"lib/testing/setup.js", "testing/setup.js"} <= found.files


def test_an_inherited_base_url_is_resolved_from_the_file_that_sets_it() -> None:
    tree = {
        "tsconfig.base.json": tsconfig(baseUrl="src", paths={"@app/*": ["*"]}),
        "packages/web/tsconfig.json": json.dumps({"extends": "../../tsconfig.base.json"}),
        "src/testing/setup.js": "",
        "packages/web/.mocharc.json": json.dumps({"require": ["@app/testing/setup"]}),
        "packages/web/package.json": manifest("web"),
    }
    assert "src/testing/setup.js" in full(tree).files


def test_own_paths_resolve_from_an_inherited_base_url() -> None:
    # the base url comes from the extended file, resolved from its own directory
    tree = {
        "configs/tsconfig.base.json": tsconfig(baseUrl="../src"),
        "tsconfig.json": tsconfig(extends="./configs/tsconfig.base.json", paths={"@app/*": ["*"]}),
        "src/testing/setup.js": "",
        ".mocharc.json": json.dumps({"require": ["@app/testing/setup"]}),
    }
    assert "src/testing/setup.js" in full(tree).files


def test_a_later_extends_entry_replaces_an_earlier_ones_paths() -> None:
    tree = {
        "a.json": tsconfig(paths={"@x/*": ["./*"]}),
        "b.json": tsconfig(paths={"@y/*": ["./*"]}),
        "tsconfig.json": tsconfig(extends=["./a.json", "./b.json"], baseUrl="lib"),
        "lib/testing/x.js": "",
        "lib/testing/y.js": "",
        ".mocharc.json": json.dumps({"require": ["@x/testing/x", "@y/testing/y"]}),
    }
    found = full(tree)
    assert "lib/testing/y.js" in found.files  # b's paths, from the extender's baseUrl
    assert "lib/testing/x.js" not in found.files  # a's were replaced (TypeScript does not merge)


def test_a_tsconfig_with_comments_and_trailing_commas_is_read() -> None:
    text = (
        '{\n  // where tests import from\n  "compilerOptions": {\n'
        '    "baseUrl": ".", /* root */\n    "paths": { "@app/*": ["src/*",], },\n  },\n}\n'
    )
    tree = {
        "tsconfig.json": text,
        "src/testing/setup.js": "",
        ".mocharc.json": json.dumps({"require": ["@app/testing/setup"]}),
    }
    found = full(tree)
    assert "src/testing/setup.js" in found.files
    assert blocking(found) == []


def test_a_paths_target_that_does_not_exist_is_silent() -> None:
    tree = {
        "tsconfig.json": tsconfig(baseUrl="src", paths={"*": ["types/*"]}),
        "jest.config.js": "module.exports = { setupFilesAfterEnv: ['@testing-library/jest-dom'] };",
    }
    found = full(tree)
    assert found.files == frozenset()
    assert blocking(found) == []


def test_an_exact_pattern_reads_every_existing_target() -> None:
    tree = {
        "tsconfig.json": tsconfig(
            baseUrl=".", paths={"@setup": ["src/setup.ts", "lib/setup.js", "missing/setup.js"]}
        ),
        "src/setup.ts": "",
        "lib/setup.js": "",
        ".mocharc.json": json.dumps({"require": ["@setup"]}),
    }
    found = full(tree)
    assert {"src/setup.ts", "lib/setup.js"} <= found.files
    assert blocking(found) == []


def test_a_preset_by_name_through_tsconfig_paths() -> None:
    tree = {
        **PRESET,
        **PRESET_CONFIG,
        "tsconfig.json": tsconfig(baseUrl=".", paths={"my-preset/*": ["tools/preset/*"]}),
    }
    assert "tools/preset/jest-preset.js" in full(tree).configs


def test_an_unreadable_tsconfig_that_sets_paths_or_a_base_url_blocks() -> None:
    tree = {
        "tsconfig.json": '{ "compilerOptions": { "paths": { "@app/*": ["src/*"] } ',
        "jest.config.js": "module.exports = {};",
    }
    assert blocking(full(tree)) == [(ScanIssue.UNREADABLE, "tsconfig.json", None)]


def test_an_unreadable_tsconfig_without_paths_or_a_base_url_is_ignored() -> None:
    tree = {"tsconfig.json": '{ "compilerOptions": { "strict": true ', "jest.config.js": "{}"}
    assert blocking(full(tree)) == []


@pytest.mark.parametrize(
    "where", ["tests/fixtures/app/tsconfig.json", "node_modules/@tsconfig/node20/tsconfig.json"]
)
def test_tsconfigs_in_fixtures_and_installed_packages_are_ignored(where: str) -> None:
    tree = {
        where: tsconfig(paths={"@app/*": ["../../../src/*"]}),
        "src/testing/setup.js": "",
        ".mocharc.json": json.dumps({"require": ["@app/testing/setup"]}),
    }
    assert "src/testing/setup.js" not in full(tree).files


def test_an_extends_cycle_ends() -> None:
    tree = {
        "a.json": tsconfig(extends="./b.json", paths={"@app/*": ["src/*"]}),
        "b.json": tsconfig(extends="./a.json"),
        "tsconfig.json": tsconfig(extends="./a.json"),
        "src/x.js": "",
        ".mocharc.json": json.dumps({"require": ["@app/x"]}),
    }
    found = full(tree)
    assert "src/x.js" in found.files
    assert blocking(found) == []


def test_more_path_patterns_than_the_cap_block(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(test_scan, "MAX_PATH_ALIASES", 2)
    tree = {"tsconfig.json": tsconfig(paths={"@a/*": ["a/*"], "@b/*": ["b/*"], "@c/*": ["c/*"]})}
    assert blocking(full(tree)) == [(ScanIssue.TOO_DEEP, "", None)]


# ---------------------------------------------------------------- moduleDirectories, modulePaths


@pytest.mark.parametrize(
    "option", ["moduleDirectories: ['node_modules', 'src']", "modulePaths: ['<rootDir>/src']"]
)
def test_jest_module_directories_do_not_resolve_setup_values(option: str) -> None:
    # jest resolves its options without them (checked); a test's own imports use them, which the
    # final-run comparison covers (runner_config.DISCOVERY_KEYS)
    tree = {
        "src/testing/setup.js": "",
        "jest.config.js": f"module.exports = {{ setupFiles: ['testing/setup'], {option} }};",
    }
    found = full(tree)
    assert "src/testing/setup.js" not in found.files
    assert blocking(found) == []


# ---------------------------------------------------------------- edges


def test_a_node_path_directory_with_a_manifest_reads_its_entry() -> None:
    tree = {
        "package.json": manifest("root", scripts={"test": "NODE_PATH=src jest"}),
        "src/mylib/package.json": json.dumps({"main": "lib.js"}),
        "src/mylib/lib.js": "",
        "jest.config.js": "module.exports = { setupFiles: ['mylib'] };",
    }
    assert "src/mylib/lib.js" in full(tree).files


def test_a_node_path_leaving_the_tree_or_into_installed_packages_names_nothing() -> None:
    script = "NODE_PATH=../x:node_modules:./node_modules/.bin jest"
    found = full({**NODE_PATH_SETUP, "package.json": manifest("root", scripts={"test": script})})
    assert found.files == frozenset()
    assert blocking(found) == []


def test_a_paths_target_leaving_the_tree_or_into_installed_packages_names_nothing() -> None:
    tree = {
        "tsconfig.json": tsconfig(baseUrl=".", paths={"*": ["node_modules/*", "../outside/*"]}),
        "node_modules/x/index.js": "",
        ".mocharc.json": json.dumps({"require": ["x"]}),
    }
    found = full(tree)
    assert found.files == frozenset()
    assert blocking(found) == []


def test_a_base_url_leaving_the_tree_maps_nothing() -> None:
    tree = {
        "tsconfig.json": tsconfig(baseUrl="../..", paths={"@app/*": ["src/*"]}),
        "src/x.js": "",
        ".mocharc.json": json.dumps({"require": ["@app/x"]}),
    }
    found = full(tree)
    assert "src/x.js" not in found.files
    assert blocking(found) == []


def test_malformed_paths_entries_are_skipped_and_the_rest_read() -> None:
    paths = {"a/*/b/*": ["x/*"], "@x/*": "src/*", "@y/*": ["src/*", 3]}
    tree = {
        "tsconfig.json": tsconfig(baseUrl=".", paths=paths),
        "src/y.js": "",
        "x/z.js": "",
        ".mocharc.json": json.dumps({"require": ["@y/y", "@x/y", "a/z/b/z"]}),
    }
    found = full(tree)
    assert found.files == frozenset({"src/y.js"})
    assert blocking(found) == []


@pytest.mark.parametrize("extends", ["configs/base.json", "../outside.json"])
def test_an_extends_naming_a_package_or_leaving_the_tree_is_not_followed(extends: str) -> None:
    # TypeScript takes a non-relative `extends` for a package name, not a path
    tree = {
        "tsconfig.json": tsconfig(extends=extends),
        "configs/base.json": tsconfig(paths={"@app/*": ["../src/*"]}),
        "src/x.js": "",
        ".mocharc.json": json.dumps({"require": ["@app/x"]}),
    }
    found = full(tree)
    assert "src/x.js" not in found.files
    assert blocking(found) == []


def test_a_tsconfig_the_host_cannot_read_blocks() -> None:
    files = {"tsconfig.json": "", "jest.config.js": "module.exports = {};"}
    found = setup_files(OpaqueTree(COMMIT, files, frozenset({"tsconfig.json"})))
    assert blocking(found) == [(ScanIssue.UNREADABLE, "tsconfig.json", None)]


def test_more_tsconfig_files_than_the_cap_block(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(test_scan, "MAX_CONFIG_FILES", 1)
    tree = {"tsconfig.json": tsconfig(baseUrl="."), "packages/a/tsconfig.json": tsconfig()}
    assert blocking(full(tree)) == [(ScanIssue.TOO_MANY, "", None)]


@pytest.mark.parametrize(
    "keys",
    [
        {"overrides": {".": "file:./tools/env"}},  # `.` names the parent: none at the top
        {"resolutions": {"**": "file:./tools/env"}},  # no package named
        {"overrides": {"some-lib": ["file:./tools/env"]}},  # not an override
    ],
)
def test_an_override_naming_no_package_is_ignored(keys: dict[str, Any]) -> None:
    tree = {
        "package.json": manifest("root", **keys),
        "tools/env/index.js": "",
        "jest.config.js": "module.exports = { testEnvironment: 'my-env' };",
    }
    found = full(tree)
    assert "tools/env/index.js" not in found.files
    assert blocking(found) == []


def test_a_scoped_override_with_a_version_names_the_scoped_package() -> None:
    tree = {
        "package.json": manifest("root", resolutions={"@scope/my-env@1.0.0": "file:./tools/env"}),
        "tools/env/index.js": "",
        "jest.config.js": "module.exports = { testEnvironment: '@scope/my-env' };",
    }
    assert "tools/env/index.js" in full(tree).files


# ---------------------------------------------------------------- after spec review


def test_inherited_paths_without_a_base_url_resolve_from_the_extending_file_too() -> None:
    # tsconfig-paths 4.2 loaded src/x.js (the root file's directory); TypeScript takes
    # configs/src/y.js (the directory of the file setting `paths`): both count
    tree = {
        "configs/tsconfig.base.json": tsconfig(paths={"@app/*": ["src/*"]}),
        "tsconfig.json": tsconfig(extends="./configs/tsconfig.base.json"),
        "src/x.js": "",
        "configs/src/y.js": "",
        ".mocharc.json": json.dumps({"require": ["@app/x", "@app/y"]}),
    }
    assert {"src/x.js", "configs/src/y.js"} <= full(tree).files


SHELL_SETUP = {
    "src/testing/setup.js": "",
    ".mocharc.json": json.dumps({"require": ["testing/setup"]}),
}


@pytest.mark.parametrize(
    ("name", "text"),
    [
        ("scripts/test.sh", "#!/bin/sh\nexport NODE_PATH=src\nmocha\n"),
        ("scripts/ci.bash", 'cd "$(dirname "$0")/.."\nNODE_PATH=./src mocha\n'),
        ("Makefile", "export NODE_PATH := src\ntest:\n\tmocha\n"),
        ("Makefile", "NODE_PATH ?= $(CURDIR)/src\ntest:\n\tmocha\n"),
        ("Makefile", "test:\n\tNODE_PATH=src mocha\n"),
        ("justfile", "test:\n  NODE_PATH=src mocha\n"),
    ],
)
def test_a_node_path_a_shell_file_sets_counts(name: str, text: str) -> None:
    tree = {**SHELL_SETUP, "package.json": manifest("root", scripts={"test": "sh x"}), name: text}
    found = full(tree)
    assert "src/testing/setup.js" in found.files
    assert blocking(found) == []


def test_a_node_path_a_shell_file_sets_that_the_scan_cannot_read_blocks() -> None:
    tree = {**SHELL_SETUP, "scripts/test.sh": "export NODE_PATH=$SRC\nmocha\n"}
    assert blocking(full(tree)) == [(ScanIssue.UNREAD_VALUE, "scripts/test.sh", "NODE_PATH")]


@pytest.mark.parametrize(
    "script",
    [
        "cd packages/web && NODE_PATH=src mocha",
        "cd packages && cd web && NODE_PATH=src mocha",
        "pushd packages/web; NODE_PATH=src mocha",
    ],
)
def test_a_node_path_set_after_a_cd_is_resolved_from_where_it_moved(script: str) -> None:
    tree = {
        "package.json": manifest("root", scripts={"test": script}),
        "packages/web/src/testing/setup.js": "",
        "packages/web/.mocharc.json": json.dumps({"require": ["testing/setup"]}),
    }
    found = full(tree)
    assert "packages/web/src/testing/setup.js" in found.files
    assert blocking(found) == []  # root `src/` is empty, but the moved-to one is not


def test_a_test_command_node_path_after_a_cd_counts() -> None:
    tree = {
        "package.json": manifest("root"),
        "packages/web/src/testing/setup.js": "",
        "packages/web/.mocharc.json": json.dumps({"require": ["testing/setup"]}),
    }
    found = full(tree, test_cmd="cd packages/web && NODE_PATH=src npx mocha")
    assert "packages/web/src/testing/setup.js" in found.files
    assert blocking(found) == []


@pytest.mark.parametrize(
    ("scripts", "test_cmd", "where"),
    [
        ({"test": "tsc && NODE_PATH=dist mocha"}, None, "package.json"),
        ({"test:unit": "NODE_PATH=build/src jest"}, None, "package.json"),
        ({}, "NODE_PATH=dist npx mocha", ""),
    ],
)
def test_a_test_node_path_to_a_directory_holding_no_file_blocks(
    scripts: dict[str, str], test_cmd: str | None, where: str
) -> None:
    tree = {"package.json": manifest("root", scripts=scripts), "src/a.ts": ""}
    found = full(tree, test_cmd=test_cmd)
    assert blocking(found) == [(ScanIssue.MISSING, where, "NODE_PATH")]


def test_a_non_test_script_node_path_to_a_built_directory_does_not_block() -> None:
    tree = {"package.json": manifest("root", scripts={"start": "NODE_PATH=dist node dist/a.js"})}
    assert blocking(full(tree)) == []


TS_PROJECT = {
    "config/ts/test.json": tsconfig(baseUrl="../../src"),
    "src/testing/setup.js": "",
    ".mocharc.json": json.dumps({"require": ["tsconfig-paths/register", "testing/setup"]}),
}


@pytest.mark.parametrize(
    "where",
    [
        {
            "package.json": manifest(
                "root", scripts={"test": "TS_NODE_PROJECT=config/ts/test.json mocha"}
            )
        },
        {
            "package.json": manifest(
                "root", scripts={"test": "ts-node --project config/ts/test.json x.ts"}
            )
        },
        {
            "package.json": manifest(
                "root", scripts={"test": "tsx --tsconfig=config/ts/test.json x.ts"}
            )
        },
        {"package.json": manifest("root", scripts={"test": "ts-node -P config/ts/test.json x.ts"})},
        {"package.json": manifest("root"), ".env.test": "TS_NODE_PROJECT=config/ts/test.json"},
        {
            "package.json": manifest("root"),
            "Makefile": "export TS_NODE_PROJECT=config/ts/test.json\n",
        },
    ],
)
def test_a_tsconfig_named_by_ts_node_project_or_a_flag_is_read(where: dict[str, str]) -> None:
    found = full({**TS_PROJECT, **where})
    assert "src/testing/setup.js" in found.files
    assert blocking(found) == []


def test_ts_node_project_naming_a_directory_reads_its_tsconfig() -> None:
    tree = {
        "config/ts/tsconfig.json": tsconfig(baseUrl="../../src"),
        "src/testing/setup.js": "",
        ".mocharc.json": json.dumps({"require": ["tsconfig-paths/register", "testing/setup"]}),
        "package.json": manifest("root", scripts={"test": "TS_NODE_PROJECT=config/ts mocha"}),
    }
    assert "src/testing/setup.js" in full(tree).files


def test_a_ts_node_project_the_scan_cannot_read_blocks() -> None:
    tree = {
        **TS_PROJECT,
        "package.json": manifest("root", scripts={"test": "TS_NODE_PROJECT=$C mocha"}),
    }
    assert blocking(full(tree)) == [(ScanIssue.UNREAD_VALUE, "package.json", "TS_NODE_PROJECT")]


def test_a_dynamic_project_flag_is_not_read_and_does_not_block() -> None:
    tree = {**TS_PROJECT, "package.json": manifest("root", scripts={"test": "tsc -p $CFG"})}
    found = full(tree)
    assert "src/testing/setup.js" not in found.files
    assert blocking(found) == []


def test_ts_node_baseurl_is_a_root_and_resolves_paths() -> None:
    tree = {
        "tsconfig.json": tsconfig(paths={"@app/*": ["*"]}),
        "src/testing/setup.js": "",
        "src/testing/other.js": "",
        ".mocharc.json": json.dumps(
            {"require": ["tsconfig-paths/register", "testing/setup", "@app/testing/other"]}
        ),
        "package.json": manifest("root", scripts={"test": "TS_NODE_BASEURL=./src mocha"}),
    }
    assert {"src/testing/setup.js", "src/testing/other.js"} <= full(tree).files


@pytest.mark.parametrize("name", [".env", "scripts/test.sh"])
def test_a_settings_file_the_host_cannot_read_is_reported_without_blocking(name: str) -> None:
    # a symlinked `.env` or an encrypted one reads as None; nothing in the sandbox decrypts it
    files = {name: "", "jest.config.js": "module.exports = {};"}
    found = setup_files(OpaqueTree(COMMIT, files, frozenset({name})))
    assert blocking(found) == []
    assert [(w.kind, w.path) for w in found.warnings] == [(ScanIssue.UNREADABLE, name)]


def test_more_path_targets_than_the_cap_block(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(test_scan, "MAX_PATH_ALIASES", 2)
    tree = {"tsconfig.json": tsconfig(paths={"@a/*": ["a/*", "b/*", "c/*"]})}
    assert blocking(full(tree)) == [(ScanIssue.TOO_DEEP, "", None)]


def test_a_dynamic_cd_is_not_followed() -> None:
    tree = {
        "package.json": manifest(
            "root", scripts={"test": "cd $PKG && cd -P ~/x && NODE_PATH=src mocha"}
        ),
        "src/testing/setup.js": "",
        ".mocharc.json": json.dumps({"require": ["testing/setup"]}),
    }
    found = full(tree)
    assert "src/testing/setup.js" in found.files  # from the package itself
    assert blocking(found) == []


def test_a_cd_or_a_project_flag_leaving_the_tree_names_nothing() -> None:
    script = "cd ../elsewhere && tsc -p ../x.json && NODE_PATH=src mocha"
    tree = {
        "package.json": manifest("root", scripts={"test": script}),
        "src/testing/setup.js": "",
        ".mocharc.json": json.dumps({"require": ["testing/setup"]}),
    }
    found = full(tree)
    assert "src/testing/setup.js" in found.files
    assert blocking(found) == []


def test_more_cds_than_the_cap_are_not_followed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(test_scan, "MAX_MOVES", 2)
    script = "cd a && cd ../b && cd ../c && NODE_PATH=src mocha"
    tree = {
        "package.json": manifest("root", scripts={"build": script}),
        "a/src/x.js": "",
        "c/src/x.js": "",
        ".mocharc.json": json.dumps({"require": ["x"]}),
    }
    found = full(tree)
    assert "a/src/x.js" in found.files
    assert "c/src/x.js" not in found.files


# ---------------------------------------------------------------- after the second spec review


@pytest.mark.parametrize(
    ("name", "text"),
    [
        ("bin/run.sh", 'NODE_PATH=src exec node "$@"\n'),
        ("Makefile", "test:\n\tNODE_PATH=src mocha $(ARGS)\n"),
        ("Makefile", "NODE_PATH = src\ntest:\n\tmocha\n"),
    ],
)
def test_a_command_after_a_shell_assignment_is_not_its_value(name: str, text: str) -> None:
    found = full({**SHELL_SETUP, name: text})
    assert "src/testing/setup.js" in found.files
    assert blocking(found) == []


@pytest.mark.parametrize("script", ["start:inspect", "publish:latest", "attest", "respect"])
def test_a_script_name_merely_containing_test_is_not_a_test_script(script: str) -> None:
    tree = {"package.json": manifest("root", scripts={script: "NODE_PATH=dist node dist/a.js"})}
    assert blocking(full(tree)) == []


@pytest.mark.parametrize("script", ["test", "test:unit", "unit-test", "e2e", "spec.ci"])
def test_a_test_script_name_is_a_whole_word(script: str) -> None:
    tree = {"package.json": manifest("root", scripts={script: "NODE_PATH=dist mocha"})}
    assert blocking(full(tree)) == [(ScanIssue.MISSING, "package.json", "NODE_PATH")]


@pytest.mark.parametrize("spec", ["..", "file:.."])
def test_a_dependency_on_the_parent_directory_is_an_alias(spec: str) -> None:
    tree = {
        "package.json": manifest("the-lib", main="index.js"),
        "index.js": "",
        "example/package.json": manifest("app", dependencies={"my-lib": spec}),
        "example/jest.config.js": "module.exports = { setupFiles: ['my-lib'] };",
    }
    found = full(tree)
    assert "index.js" in found.files
    assert blocking(found) == []


def test_a_short_flag_naming_a_non_json_file_is_not_a_tsconfig() -> None:
    tree = {
        "package.json": manifest("root", scripts={"copy": "cp -p src/config.js dist/"}),
        "src/config.js": 'export default { "baseUrl": broken',
    }
    assert blocking(full(tree)) == []


def test_the_same_unreadable_setting_twice_is_reported_once() -> None:
    script = "NODE_PATH=$SRC jest && NODE_PATH=$SRC mocha"
    found = full({**NODE_PATH_SETUP, "package.json": manifest("root", scripts={"test": script})})
    assert blocking(found) == [(ScanIssue.UNREAD_VALUE, "package.json", "NODE_PATH")]


# ---------------------------------------------------------------- after the final review


@pytest.mark.parametrize("name", ["util/setup", "test/setup", "constants/setup"])
def test_a_name_under_a_directory_called_like_a_node_module_is_looked_up(name: str) -> None:
    # node loaded each from NODE_PATH=src: only the whole name `util` is node's own
    config = f"module.exports = {{ setupFiles: ['{name}'] }};"
    script = {"package.json": manifest("root", scripts={"test": "NODE_PATH=src jest"})}
    assert (
        f"src/{name}.js" in full({**script, "jest.config.js": config, f"src/{name}.js": ""}).files
    )
    paths = {"tsconfig.json": tsconfig(paths={f"{name.split('/')[0]}/*": ["qa/*"]})}
    assert "qa/setup.js" in full({**paths, "jest.config.js": config, "qa/setup.js": ""}).files


@pytest.mark.parametrize(
    ("name", "text"),
    [
        ("t.sh", 'export "NODE_PATH=src"\nmocha "test/**/*.js"\n'),
        ("t.sh", 'export NODE_PATH=src\necho "NODE_PATH=$NODE_PATH"\nmocha "test/**/*.js"\n'),
        ("t.sh", "export NODE_PATH=src\n# export NODE_PATH=$(npm root -g)\nmocha\n"),
        ("t.sh", 'sh -c "NODE_PATH=\'src\' mocha" "x"\n'),
        ("t.sh", 'sh -c "sh -c \\"NODE_PATH=src\\" x"\n'),
        ("t.sh", "NODE_PATH=s\\rc mocha\n"),
        ("t.sh", "NODE_PATH=src:${NODE_PATH} mocha\n"),
        ("justfile", "t:\n  NODE_PATH={{justfile_directory()}}/src mocha\n"),
        ("justfile", 'export NODE_PATH := "src" # where\n'),
    ],
)
def test_a_shell_word_is_read_as_the_shell_reads_it(name: str, text: str) -> None:
    found = full({**SHELL_SETUP, name: text})
    assert "src/testing/setup.js" in found.files
    assert blocking(found) == []


@pytest.mark.parametrize(
    "script",
    [
        'env "NODE_PATH=src" mocha "test/**/*.js"',
        'concurrently "cross-env NODE_PATH=src mocha" "tsc -w"',
        "cross-env 'TS_NODE_PROJECT=config/ts/test.json' mocha 'test/**/*.ts'",
        'concurrently "ts-node -P config/ts/test.json x.ts" "tsc -w"',
    ],
)
def test_a_quoted_setting_or_flag_in_a_script_ends_at_its_quote(script: str) -> None:
    found = full({**TS_PROJECT, "package.json": manifest("root", scripts={"test": script})})
    assert "src/testing/setup.js" in found.files
    assert blocking(found) == []


@pytest.mark.parametrize(
    ("name", "text"),
    [
        ("justfile", "t:\n  NODE_PATH={{root}}/src mocha\n"),
        ("justfile", 'export NODE_PATH := justfile_directory() / "src"\n'),
        ("justfile", 'NODE_PATH := "a" + "b"\n'),
        ("justfile", "NODE_PATH := source_dir\n"),
        ("t.sh", 'NODE_PATH="$(cd "$(dirname "$0")" && pwd)/src" mocha\n'),
        ("t.sh", "NODE_PATH=$(oops mocha\n"),
        ("t.sh", "NODE_PATH=`oops` mocha\n"),
        ("t.sh", "NODE_PATH='oops mocha\n"),
        ("t.sh", "sh -c \"NODE_PATH=it's\" 'x'\n"),
        ("t.sh", 'sh -c "NODE_PATH=\\"$X/src\\" mocha"\n'),
        ("t.sh", 'sh -c "NODE_PATH=\\"src mocha"\n'),
        ("t.sh", 'sh -c "x \\"NODE_PATH=src\\"/lib y"\n'),
        ("t.sh", 'echo "hello\nworld" && NODE_PATH="src" mocha\n'),
        ("t.sh", 'echo "a\nb" && export NODE_PATH="\nsrc"\n'),
        ("t.sh", 'export NODE_PATH="src:\nlib"\n'),
        ("t.sh", "NODE_PATH=lib:\\\nsrc mocha\n"),
        ("t.sh", 'env "NODE_PATH=$PWD"/src mocha\n'),
        ("t.sh", "env \"NODE_PATH=$PWD\"'/src' mocha\n"),
        ("t.sh", "sh -c 'NODE_PATH='\"$DIR\"' mocha'\n"),
        ("t.sh", "sh -c 'NODE_PATH='\"$DIR\"'/src mocha'\n"),
        ("Makefile", "export NODE_PATH := lib:\\\n  src\n"),
    ],
)
def test_a_shell_or_just_expression_the_scan_cannot_read_blocks(name: str, text: str) -> None:
    found = full({**SHELL_SETUP, name: text})
    assert blocking(found) == [(ScanIssue.UNREAD_VALUE, name, "NODE_PATH")]


def test_a_type_declaration_named_by_paths_is_not_code() -> None:
    tree = {
        "tsconfig.json": tsconfig(paths={"shim": ["types/shim.d.ts"]}),
        "types/shim.d.ts": "export * from './gone.js';",
        "jest.config.js": "module.exports = require('shim');",
    }
    found = full(tree)
    assert found.configs == frozenset()
    assert blocking(found) == []


def test_a_tarball_alias_does_not_hide_the_package_of_that_name() -> None:
    tree = {
        **PRESET,
        "package.json": manifest("root"),
        "e2e/package.json": manifest("e2e", dependencies={"@org/real-preset": "file:./p.tgz"}),
        "jest.config.js": "module.exports = { preset: '@org/real-preset' };",
    }
    found = full(tree)
    assert "tools/preset/jest-preset.js" in found.configs  # still read, though it blocks
    assert (ScanIssue.WORKSPACE_IMPORT, "jest.config.js", "preset") in blocking(found)


def test_a_json_file_after_a_short_flag_that_is_no_tsconfig_is_ignored() -> None:
    tree = {
        "package.json": manifest("root", scripts={"copy": "cp -p data.json dist/"}),
        "data.json": '{"paths": 1}\n{"paths": 2}\n',
    }
    assert blocking(full(tree)) == []


def test_inherited_paths_count_once_however_many_files_extend_them() -> None:
    paths = {f"@p{i}/*": [f"p{i}/*"] for i in range(100)}
    tree = {"tsconfig.json": tsconfig(paths=paths)}
    for i in range(150):
        tree[f"packages/k{i}/tsconfig.json"] = json.dumps({"extends": "../../tsconfig.json"})
    assert blocking(full(tree)) == []


def test_more_settings_than_the_cap_block(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(test_scan, "MAX_SETTINGS", 2)
    capped = [(ScanIssue.TOO_DEEP, "", "NODE_PATH")]
    assert blocking(full({"t.sh": "NODE_PATH=a x\n" * 3})) == capped
    named = {f"{d}/tsconfig.json": tsconfig() for d in "abc"}
    assert blocking(full({**named, "t.sh": "tsc -p a\ntsc -p b\ntsc -p c\n"})) == capped
    assert blocking(full({".env": "NODE_PATH=a\n" * 3})) == capped


def test_more_lookups_than_the_cap_block(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(test_scan, "MAX_LOOKUPS", 3)
    config = {"jest.config.js": "module.exports = { setupFiles: ['x'] };"}
    wide = {**config, "tsconfig.json": tsconfig(paths={"*": ["a/*", "b/*", "c/*"], "y": ["y"]})}
    found = full(wide)
    assert blocking(found) == [(ScanIssue.WORKSPACE_IMPORT, "jest.config.js", "setupFiles")]
    assert "too many places to look" in next(w.message for w in found.warnings if w.blocking)


@pytest.mark.parametrize(
    ("name", "text"),
    [
        (".env", "NODE_PATH=a" + " " * 900_000 + "b"),
        ("Makefile", "NODE_PATH = a" + " " * 900_000 + "b"),
        ("t.sh", "NODE_PATH=$(" * 80_000),
        ("t.sh", '"' + "NODE_PATH='x' " * 60_000),
        ("t.sh", "cd $(" * 150_000),
        ("t.sh", "".join(f"NODE_PATH=d{i} x\n" for i in range(9_000))),
    ],
)
def test_a_hostile_settings_file_is_read_in_bounded_time(name: str, text: str) -> None:
    files = {name: text, **{f"f{i}/x.js": "" for i in range(3_000)}}
    start = time.monotonic()
    full(files)
    assert time.monotonic() - start < 10  # seconds; quadratic reading took minutes to hours


def test_a_flag_naming_a_directory_reads_its_tsconfig_for_every_config_that_needs_it() -> None:
    config = "module.exports = { setupFiles: ['testing/setup'] };"
    tree = {
        "package.json": manifest("root", scripts={"build": "tsc -p config/ts"}),
        "config/ts/tsconfig.json": tsconfig(baseUrl="../../src"),
        "src/testing/setup.js": "",
        "jest.config.js": config,
        "packages/a/jest.config.js": config,
    }
    assert "src/testing/setup.js" in full(tree).files


# ---------------------------------------------------------------- after the fourth review


@pytest.mark.parametrize(
    "text",
    [
        'sh -c "NODE_PATH=\\"src\\" jest"',
        'sh -c "env \\"NODE_PATH=src\\" jest"',
        "echo 'C:\\' && NODE_PATH='src' mocha",
        'V="$(grep "a # b" f)" NODE_PATH=src mocha',
        'node -e "\nx" && echo "fix #3; issue #4" && NODE_PATH=src mocha',
        'env "NODE_PATH=" x; NODE_PATH=src mocha',
        'grep "^NODE_PATH=" f; NODE_PATH=src mocha',
        "bash -c \"env 'NODE_PATH=src' mocha -g 'foo bar'\"",
        'concurrently "cross-env \'NODE_PATH=src\' mocha" "tsc -w"',
        "sh -c \"NODE_PATH=''src'' mocha\"",
    ],
)
def test_a_setting_among_quotes_is_read(text: str) -> None:
    found = full({**SHELL_SETUP, "t.sh": text})
    assert "src/testing/setup.js" in found.files
    assert blocking(found) == []
    assert "src/testing/setup.js" in full(SHELL_SETUP, test_cmd=text).files


def test_a_commented_setting_is_not_read() -> None:
    assert blocking(full({**SHELL_SETUP, "t.sh": "mocha # NODE_PATH=$OLD\n"})) == []


def test_a_flag_names_a_tsconfig_that_only_extends_another() -> None:
    tree = {
        "package.json": manifest("root", scripts={"test": "ts-node -P config/test.json x.ts"}),
        "config/test.json": json.dumps({"extends": "./base.json"}),
        "config/base.json": tsconfig(baseUrl="../src"),
        **SHELL_SETUP,
    }
    assert "src/testing/setup.js" in full(tree).files


def test_a_tsconfig_a_flag_names_that_the_host_cannot_read_blocks() -> None:
    script = manifest("root", scripts={"test": "ts-node -P config/test.json x.ts"})
    files = {"package.json": script, "config/test.json": ""}
    found = setup_files(OpaqueTree(COMMIT, files, frozenset({"config/test.json"})))
    assert blocking(found) == [(ScanIssue.UNREADABLE, "config/test.json", None)]


@pytest.mark.parametrize(
    ("name", "value", "entry"),
    [("util", "util/setup", "packages/p/setup.js"), ("test", "test", "packages/p/index.js")],
)
def test_a_repo_package_may_share_a_builtins_name(name: str, value: str, entry: str) -> None:
    tree = {
        "packages/p/package.json": manifest(name),
        entry: "",
        "jest.config.js": f"module.exports = {{ setupFiles: ['{value}'] }};",
    }
    found = full(tree)
    assert entry in found.files
    assert blocking(found) == []


def test_a_cd_into_a_joined_quoted_path_is_followed() -> None:
    tree = {**SHELL_SETUP, "t.sh": 'cd "a"/b && NODE_PATH=../../src mocha\n'}
    assert "src/testing/setup.js" in full(tree).files


def test_more_cds_than_the_cap_block_only_with_a_setting() -> None:
    cds = "".join(f"cd d{n} && cd ..\n" for n in range(40))
    assert blocking(full({"t.sh": cds})) == []
    found = full({"t.sh": cds + "cd app && NODE_PATH=src mocha\n"})
    assert blocking(found) == [(ScanIssue.TOO_DEEP, "t.sh", "NODE_PATH")]


def test_entries_and_directories_count_toward_the_settings_cap() -> None:
    cds = "".join(f"cd d{n}\n" for n in range(10))
    found = full({"t.sh": cds + "NODE_PATH=" + "a:" * 5000 + "a mocha\n"})
    assert blocking(found) == [(ScanIssue.TOO_DEEP, "", "NODE_PATH")]


def test_flags_that_name_no_tsconfig_do_not_count_toward_the_cap() -> None:
    text = "".join(f"mkdir -p d{n}\n" for n in range(test_scan.MAX_SETTINGS + 1))
    assert blocking(full({"t.sh": text})) == []


@pytest.mark.parametrize(
    "text", ['"NODE_PATH=' + "''" * 300_000, "NODE_PATH=" * 60_000, "NODE_PATH=$(" * 50_000]
)
def test_a_hostile_shell_file_is_read_in_linear_time(text: str) -> None:
    start = time.monotonic()
    full({"t.sh": text})
    assert time.monotonic() - start < 10
