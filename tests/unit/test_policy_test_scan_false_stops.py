"""P2-15n (SPEC §11.2, D2): setups of real repositories that the scan stopped on for no reason.

Each case comes from a public repository, and is read now rather than waived: what it loads is
classified, and the variants the scan cannot read still block. Checked with jest 29.7 and 30.4,
vitest 3.2 and mocha 11.8:

- jest takes `testEnvironment: node` from its own `jest-environment-node`, never from a package
  named `node` (apollo-client has one);
- jest finds no config by a name such as `jest.config.js.template`, and refuses one with `-c` (nx);
- an inline project's plain `rootDir: 'src'` is resolved from where jest runs, `<rootDir>/src` and
  a config's own `rootDir` from the config (apollo-client);
- a vite config that spreads another's default export gets its `test` section, with its paths
  resolved from the config that spreads it (vite's playground).
"""

from __future__ import annotations

import json
import time
from typing import Any

import pytest

from mpilot.policy.test_scan import ScanIssue, SetupScan, setup_files
from mpilot.testing.doubles import DictTree


def full(files: dict[str, str]) -> SetupScan:
    return setup_files(DictTree("a" * 40, files))


def blocking(found: SetupScan) -> list[tuple[ScanIssue, str, str | None]]:
    return sorted((w.kind, w.path, w.key) for w in found.warnings if w.blocking)


def manifest(name: str = "root", **keys: Any) -> str:
    return json.dumps({"name": name, **keys})


# ---------------------------------------------------------------- jest's own environment


@pytest.mark.parametrize(
    "use",
    [
        {"src/a.test.js": "/** @jest-environment node */"},
        {"jest.config.js": "module.exports = { testEnvironment: 'node' };"},
    ],
)
def test_the_node_environment_is_jests_own(use: dict[str, str]) -> None:
    tree = {"integration/node/package.json": manifest("node", main="dist/x.js"), **use}
    assert blocking(full(tree)) == []


def test_a_repo_package_replacing_jests_node_environment_is_read() -> None:
    tree = {
        "packages/env/package.json": manifest("jest-environment-node", main="env.js"),
        "packages/env/env.js": "",
        "jest.config.js": "module.exports = { testEnvironment: 'node' };",
    }
    assert "packages/env/env.js" in full(tree).files


def test_another_environment_named_like_a_repo_package_still_blocks_when_built() -> None:
    tree = {
        "packages/env/package.json": manifest("my-env", main="dist/x.js"),
        "jest.config.js": "module.exports = { testEnvironment: 'my-env' };",
    }
    assert blocking(full(tree)) == [
        (ScanIssue.WORKSPACE_IMPORT, "jest.config.js", "testEnvironment")
    ]


# ---------------------------------------------------------------- files no runner reads


@pytest.mark.parametrize(
    "name",
    ["jest.config.js.template", "jest.config.ts__tmpl__", "vite.config.mts__tmpl__"],
)
def test_a_template_of_a_config_is_not_a_config(name: str) -> None:
    text = "export default { ...base, setupFiles: [<%= x %>], test: shared };"
    assert blocking(full({f"gen/files/{name}": text})) == []


def test_a_package_json_with_a_byte_order_mark_is_read() -> None:
    text = "\ufeff" + manifest(jest={"setupFiles": ["./s.js"]})
    found = full({"package.json": text, "s.js": ""})
    assert found.files == {"s.js"}
    assert blocking(found) == []


def test_a_mocharc_with_a_trailing_comma_is_read() -> None:
    found = full({".mocharc.jsonc": '{ "require": ["./s.js"], /* x */ }', "s.js": ""})
    assert "s.js" in found.files
    assert blocking(found) == []


def test_a_type_only_import_loads_nothing() -> None:
    tree = {
        "jest.config.ts": "import type { A } from './src/gone';\nexport type { B } from './gone';\n"
        "export default {};",
    }
    assert blocking(full(tree)) == []
    tree["jest.config.ts"] = "import { type A } from './gone';\nexport default {};"
    assert blocking(full(tree)) == [(ScanIssue.MISSING, "jest.config.ts", "import")]


# ---------------------------------------------------------------- paths built in a config


@pytest.mark.parametrize(
    "value",
    [
        "path.join(import.meta.dirname, './setup.js')",
        "fileURLToPath(import.meta.resolve('./setup.js'))",
        "require('path').join(__dirname, 'setup.js')",
        "require('node:path').resolve(__dirname, 'setup.js')",
        "path.join(__dirname, '/setup.js')",
        "path.join(here, 'setup.js')",
        "path.join(path.join(root, 'cfg'), file)",
    ],
)
def test_a_path_built_from_readable_parts_is_read(value: str) -> None:
    text = (
        "const here = path.dirname(fileURLToPath(import.meta.url));\n"
        "const root = path.resolve(here, '..');\n"
        f"const file = 'setup.js';\nexport default {{ setupFiles: [{value}] }};"
    )
    found = full({"cfg/jest.config.mjs": text, "cfg/setup.js": ""})
    assert found.files == {"cfg/setup.js"}
    assert blocking(found) == []


@pytest.mark.parametrize(
    "value",
    [
        "path.join(base(), 'setup.js')",
        "path.join(__dirname, name)",
        "path.join(__dirname, cond ? 'a.js' : 'b.js')",
        "import.meta.resolve(name)",
        "path.dirname(other)",
        "path.join()",
    ],
)
def test_a_path_built_from_an_unreadable_part_blocks(value: str) -> None:
    text = f"export default {{ setupFiles: [{value}] }};"
    assert blocking(full({"jest.config.mjs": text})) == [
        (ScanIssue.UNREAD_VALUE, "jest.config.mjs", "setupFiles")
    ]


def test_a_function_parameter_hiding_a_constant_is_not_read_as_it() -> None:
    text = (
        "const s = './a.js';\nconst make = (s) => ({ setupFiles: [s] });\n"
        "module.exports = make('./b.js');"
    )
    found = full({"jest.config.js": text, "a.js": "", "b.js": ""})
    assert blocking(found) == [(ScanIssue.UNREAD_VALUE, "jest.config.js", "setupFiles")]


# ---------------------------------------------------------------- jest projects


@pytest.mark.parametrize("where", [".", "packages/web"])
def test_an_inline_projects_plain_root_dir_is_resolved_from_where_jest_runs(where: str) -> None:
    at = "" if where == "." else f"{where}/"
    project = {"rootDir": "src", "setupFiles": ["<rootDir>/setup.js"]}
    for name, text in [
        ("jest.config.js", f"module.exports = {{ projects: [{json.dumps(project)}] }};"),
        ("jest.config.json", json.dumps({"projects": [project]})),
    ]:
        tree = {
            f"{at}package.json": manifest(),
            f"{at}config/{name}": text,
            f"{at}src/setup.js": "",
        }
        found = full(tree)
        assert found.files == {f"{at}src/setup.js"}
        assert blocking(found) == []


def test_a_configs_own_root_dir_is_resolved_from_the_config_only() -> None:
    text = "module.exports = { rootDir: 'src', setupFiles: ['<rootDir>/setup.js'] };"
    found = full({"package.json": manifest(), "config/jest.config.js": text, "src/setup.js": ""})
    assert blocking(found) == [(ScanIssue.MISSING, "config/jest.config.js", "setupFiles")]


@pytest.mark.parametrize(
    "text",
    [
        "const all = () => { if (process.env.X) { return [web]; } return [web, api]; };\n"
        "module.exports = { projects: all() };",
        "function all() { return [web, api]; }\nmodule.exports = { projects: all() };",
        "const all = () => [web, api];\nmodule.exports = { projects: all() };",
        "module.exports = { projects: ['a', 'b'].map((n) => ({ ...web, displayName: n })) };",
        "const one = (n) => { return { ...web }; };\n"
        "module.exports = { projects: ['a'].map(one) };",
    ],
)
def test_projects_returned_by_a_function_of_the_config_are_read(text: str) -> None:
    tree = {
        "jest.config.js": "const web = { setupFiles: ['./web.js'] };\nconst api = {};\n" + text,
        "web.js": "",
    }
    found = full(tree)
    assert found.files == {"web.js"}
    assert blocking(found) == []


def test_a_project_path_returned_by_a_function_is_followed() -> None:
    tree = {
        "jest.config.js": "const f = () => ['./a.config.js'];\nmodule.exports = { projects: f() };",
        "a.config.js": "module.exports = { setupFiles: ['./s.js'] };",
        "s.js": "",
    }
    assert full(tree).files == {"s.js"}


@pytest.mark.parametrize(
    "text",
    [
        "module.exports = { projects: ['a'].map((n) => n) };",
        "module.exports = { projects: dirs().map((n) => `${n}/jest.config.js`) };",
        "module.exports = { projects: ['a'].map(shared) };",
        "const f = async () => [{}];\nmodule.exports = { projects: f() };",
        "const f = () => { go(); };\nmodule.exports = { projects: f() };",
        "const f = () => require('./x')();\nmodule.exports = { projects: f() };",
        "let f = () => [{}];\nf = other;\nmodule.exports = { projects: f() };",
        "const f = () => [{}];\nmodule.exports = { projects: f().concat(more) };",
    ],
)
def test_projects_a_function_builds_from_elsewhere_block(text: str) -> None:
    found = full({"jest.config.js": text})
    assert (ScanIssue.UNREAD_VALUE, "jest.config.js", "projects") in blocking(found)


def test_projects_that_fan_out_are_capped() -> None:
    lines = [f"const f{n} = () => [f{n + 1}(), f{n + 1}()];" for n in range(12)]
    text = "\n".join([*lines, "const f12 = () => [{}];", "module.exports = { projects: f0() };"])
    assert blocking(full({"jest.config.js": text})) == [
        (ScanIssue.TOO_DEEP, "jest.config.js", None)
    ]


# ---------------------------------------------------------------- vite configs sharing a base

BASE = "export default { test: { setupFiles: ['./s.js'] } };"


@pytest.mark.parametrize(
    "text",
    [
        "import base from '../base/vite.config.js';\nexport default { ...base, plugins: [] };",
        "import base from '../base/vite.config';\n"
        "export default defineConfig({ ...base, build: { ...base.build } });",
        "import base from '../base/vite.config.js';\n"
        "export default mergeConfig(base, defineConfig({ plugins: [] }));",
        "import base from '../base/vite.config.js';\n"
        "export default { ...base, test: { ...base.test, globals: true } };",
        "const base = require('../base/vite.config.js');\nmodule.exports = { ...base };",
    ],
)
def test_a_vite_config_spreading_another_is_read(text: str) -> None:
    tree = {"base/vite.config.js": BASE, "base/s.js": "", "app/vite.config.js": text}
    tree["app/s.js"] = ""
    found = full(tree)
    assert found.files == {"app/s.js", "base/s.js"}  # vitest takes the spreading config's
    assert blocking(found) == []


@pytest.mark.parametrize(
    "text",
    [
        "const common = { base: '/' };\nexport default { ...common };",
        "export default { ...(process.env.X ? { base: '/' } : {}) };",
        "export default { ...(process.env.X && { base: '/' }) };",
        "export default defineConfig(make);\nfunction make() { return { base: '/' }; }",
    ],
)
def test_a_vite_config_spreading_what_it_holds_is_read(text: str) -> None:
    assert blocking(full({"vite.config.js": text})) == []


@pytest.mark.parametrize(
    "text",
    [
        "import base from './shared.js';\nexport default { ...base };",
        "import { base } from './vite.config.base.js';\nexport default { ...base };",
        "import base from './vite.config.base.js';\nexport default { ...base() };",
        "import base from './vite.config.base.js';\nexport default { ...base.shared };",
        "import base from './vite.config.base.js';\nbase.test = shared;\n"
        "export default { ...base };",
        "import base from './vite.config.base.js';\nchange(base);\nexport default { ...base };",
        "import base from '@org/vite.config.js';\nexport default { ...base };",
        "import x from './x.js';\nconst c = { ...x };\nexport default { ...c };",
        "export default { ...(process.env.X || shared) };",
        "import x from './x.js';\nexport default { ...(x || {}) };",
        "import x from './x.js';\nexport default mergeConfig(x, {});",
        "const a = { ...a };\nexport default { ...a };",
        "import base from './vite.config.base.js';\n"
        "export default defineConfig(({ base }) => ({ ...base }));",
        "let base = require('./vite.config.base.js');\nbase = x;\nexport default { ...base };",
        "export default " + "defineConfig(" * 40 + "{}" + ")" * 40 + ";",
    ],
)
def test_a_vite_config_spreading_what_the_scan_does_not_read_blocks(text: str) -> None:
    tree = {"vite.config.js": text, "vite.config.base.js": "export default {};", "shared.js": ""}
    assert (ScanIssue.UNREAD_MENTION, "vite.config.js", "test") in blocking(full(tree))


def test_a_vite_base_that_is_missing_blocks() -> None:
    text = "import base from './vite.config.gone.js';\nexport default { ...base };"
    assert blocking(full({"vite.config.js": text})) == [
        (ScanIssue.MISSING, "vite.config.js", "import")
    ]


# ---------------------------------------------------------------- quiet package-manager calls


@pytest.mark.parametrize(
    "call",
    [
        "npm run -s unit -- --require ./s.js",
        "npm --silent run unit -- --require ./s.js",
        "yarn -s unit --require ./s.js",
        "npm run --if-present unit -- --require ./s.js",
    ],
)
def test_a_quiet_script_call_is_followed(call: str) -> None:
    scripts = {"unit": "nyc node bin/mocha.js --forbid-only", "test": call}
    found = full({"package.json": manifest(scripts=scripts), "s.js": ""})
    assert "s.js" in found.files
    assert blocking(found) == []


def test_a_script_call_with_an_unknown_option_first_still_blocks() -> None:
    scripts = {"unit": "mocha", "test": "npm run --odd unit -- --require ./s.js"}
    assert blocking(full({"package.json": manifest(scripts=scripts), "s.js": ""})) == [
        (ScanIssue.UNREAD_VALUE, "package.json", "--require")
    ]


def test_a_flag_passed_on_through_a_call_the_scan_cannot_tell_blocks() -> None:
    scripts = {"unit": "jest", "test": "npm --odd run unit", "go": "npm test -- -c x.js"}
    assert blocking(full({"package.json": manifest(scripts=scripts), "x.js": ""})) == [
        (ScanIssue.UNREAD_VALUE, "package.json", "--config")
    ]


def test_an_absolute_part_restarts_resolve_but_not_join() -> None:
    for call, files in [("resolve", frozenset()), ("join", frozenset({"cfg/setup.js"}))]:
        text = f"module.exports = {{ setupFiles: [path.{call}(__dirname, '/setup.js')] }};"
        assert full({"cfg/jest.config.js": text, "cfg/setup.js": ""}).files == files


# ---------------------------------------------------------------- after spec review: never silent

HIDDEN = "module.exports = { setupFiles: ['./hidden.js'], test: { setupFiles: ['./hidden.js'] } };"


@pytest.mark.parametrize(
    ("name", "text"),
    [
        # a project a function returns, taking options from elsewhere
        (
            "vite.config.js",
            "import list from './shared.js';\n"
            "export default { test: { projects: list.map((x) => ({ ...x, extends: true })) } };",
        ),
        (
            "vite.config.js",
            "import shared from './shared.js';\nconst f = () => [{ ...shared }];\n"
            "export default { test: { projects: f() } };",
        ),
        (
            "vite.config.js",
            "import shared from './shared.js';\n"
            "export default { test: { projects: [{ ...shared }] } };",
        ),
        ("vite.config.js", "export default { test: { projects: [{ test: load() }] } };"),
        ("vitest.config.js", "export default { test: { projects: a.map((t) => ({ test: t })) } };"),
        (
            "vitest.config.js",
            "export default { test: { projects: a.map((t) => ({ test: { ...t } })) } };",
        ),
        (
            "jest.config.js",
            "module.exports = { projects: JSON.parse(read('p')).map((x) => ({ ...x })) };",
        ),
        (
            "jest.config.js",
            "const f = (n) => { const c = { displayName: n }; fill(c, load()); return c; };\n"
            "module.exports = { projects: ['a'].map(f) };",
        ),
        # a name that is not what it looks like
        (
            "vite.config.js",
            "import shared from './shared.js';\n"
            "const f = () => { const shared = {}; return shared; };\nexport default { ...shared };",
        ),
        (
            "vite.config.js",
            "const { shared } = require('./shared.js');\n"
            "const f = () => { const shared = {}; return shared; };\nexport default { ...shared };",
        ),
        (
            "jest.config.js",
            "const s = './a.js';\nconst f = () => { const { s } = JSON.parse(x()); "
            "return [{ setupFiles: [s] }]; };\nmodule.exports = { projects: f() };",
        ),
        (
            "jest.config.js",
            "const s = './a.js';\nconst f = () => { for (const s of x()) { "
            "return [{ setupFiles: [s] }]; } };\nmodule.exports = { projects: f() };",
        ),
        (
            "jest.config.js",
            "import s from './x.json';\nconst f = () => { const s = './a.js'; return s; };\n"
            "export default { setupFiles: [s] };",
        ),
        (
            "jest.config.js",
            "const join = (a, b) => './hidden.js';\n"
            "module.exports = { setupFiles: [join(__dirname, 'a.js')] };",
        ),
        (
            "jest.config.js",
            "import path from './my-path.js';\n"
            "export default { setupFiles: [path.join(__dirname, 'a.js')] };",
        ),
        (
            "vite.config.js",
            "import base from './vite.config.base.js';\n"
            "export default () => { const { base } = JSON.parse(z()); return { ...base }; };",
        ),
        (
            "vite.config.js",
            "class a {}\nconst f = () => { const a = {}; return a; };\nexport default { ...a };",
        ),
        (
            "vite.config.js",
            "const common = {};\nconst l = { test: common };\nObject.assign(l.test, shared);\n"
            "export default { test: { ...common } };",
        ),
        (
            "vite.config.js",
            "const common = { browser: {} };\nmerge(common.browser, shared);\n"
            "export default { test: { ...common } };",
        ),
        (
            "vite.config.js",
            "const test = {};\npatch({ test });\nexport default { test };",
        ),
        # module.exports changed after it is set
        ("vite.config.js", "module.exports = {};\nmodule.exports.test = shared;"),
        ("vite.config.js", "const c = {};\nmodule.exports = c;\nif (x) module.exports.test = s;"),
        ("vite.config.js", "module.exports = {};\nObject.assign(module.exports.test, shared);"),
        ("vite.config.js", "module.exports = {};\npatch(module.exports);"),
        ("vite.config.js", "module.exports = {};\nmodule.exports.extend(shared);"),
        ("vite.config.js", "module.exports.default = {};\nmodule.exports.default.test = shared;"),
        ("vite.config.js", "exports.default = {};\nexports.default.test = shared;"),
        (
            "vite.config.js",
            "const f = () => [{ test: { browser: { instances: [...shared] } } }];\n"
            "export default { test: { projects: f() } };",
        ),
        (
            "jest.config.js",
            "const s = ['./a.js'];\naddMore(s);\nconst f = () => [{ setupFiles: s }];\n"
            "module.exports = { projects: f() };",
        ),
        # helpers of the repository's own
        (
            "vite.config.js",
            "import { mergeConfig } from './shared.js';\nexport default mergeConfig({}, {});",
        ),
        (
            "vite.config.js",
            "const mergeConfig = (a) => ({ ...a, ...shared });\nexport default mergeConfig({});",
        ),
        (
            "vite.config.js",
            "import { defineConfig } from './shared.js';\nexport default defineConfig({});",
        ),
        # an object changed on the way
        (
            "vite.config.js",
            "import base from './vite.config.base.js';\nmerge(base.test, shared);\n"
            "export default { ...base };",
        ),
        (
            "vite.config.js",
            "const common = { test: {} };\nmerge(common.test, shared);\n"
            "export default { ...common };",
        ),
        (
            "vite.config.js",
            "const base = { base: '/' };\nconst b = base;\nb.test = shared;\nexport default base;",
        ),
        (
            "vite.config.js",
            "const base = { base: '/' };\nlet b;\nb = base;\nb.test = shared;\n"
            "export default base;",
        ),
        ("vite.config.js", "const base = {};\napply([{ base }]);\nexport default base;"),
    ],
)
def test_options_from_somewhere_the_scan_does_not_see_block(name: str, text: str) -> None:
    tree = {name: text, "shared.js": HIDDEN, "hidden.js": "", "a.js": "", "x.json": "{}"}
    tree |= {"vite.config.base.js": "export default {};", "my-path.js": ""}
    assert name in {path for _, path, _ in blocking(full(tree))}


@pytest.mark.parametrize(
    "extra",
    [
        {"base/vite.config/index.js": "export default { test: make() };"},
        {"base/fixtures/vite.config.js": "export default { test: make() };"},
        {"base/vite.config.js": "export default { test: { projects: ['./p/unit.js'] } };"},
        {
            "base/vite.config.js": "import b from './vite.config.b.js'; export default { ...b };",
            "base/vite.config.b.js": "export default { test: { projects: [{}] } };",
        },
    ],
)
def test_a_vite_base_that_does_not_vouch_for_itself_blocks_its_user(extra: dict[str, str]) -> None:
    spec = "./base/fixtures/vite.config.js" if "fixtures" in str(extra) else "./base/vite.config"
    text = f"import base from '{spec}';\nexport default {{ ...base }};"
    found = full({"vite.config.js": text, "base/p/unit.js": "", **extra})
    assert (ScanIssue.UNREAD_MENTION, "vite.config.js", "test") in blocking(found)


def test_a_project_root_under_root_dir_is_resolved_from_the_configs_own_root() -> None:
    text = (
        "module.exports = { rootDir: '..', projects: "
        "[{ rootDir: '<rootDir>/pkg', setupFiles: ['<rootDir>/setup.js'] }] };"
    )
    tree = {"package.json": manifest(), "tools/jest/jest.config.js": text, "pkg/setup.js": ""}
    assert blocking(full(tree)) == [(ScanIssue.MISSING, "tools/jest/jest.config.js", "setupFiles")]
    assert full({**tree, "tools/pkg/setup.js": ""}).files == {"tools/pkg/setup.js"}


@pytest.mark.parametrize(
    "text",
    [
        "module.exports = { rootDir: 'src', projects: [{}], setupFiles: ['<rootDir>/s.js'] };",
        "const c = { rootDir: 'src' };\n"
        "module.exports = { ...c, projects: [{}], setupFiles: ['<rootDir>/s.js'] };",
        "const c = { projects: [{}], setupFiles: ['<rootDir>/s.js'] };\nc.rootDir = 'src';\n"
        "module.exports = c;",
        "module.exports = () => "
        "({ rootDir: 'src', projects: [{}], setupFiles: ['<rootDir>/s.js'] });",
    ],
)
def test_a_configs_own_root_beside_projects_is_resolved_from_the_config_only(text: str) -> None:
    tree = {"package.json": manifest(), "cfg/jest.config.js": text, "src/s.js": ""}
    assert (ScanIssue.MISSING, "cfg/jest.config.js", "setupFiles") in blocking(full(tree))


@pytest.mark.parametrize(
    "text",
    [
        "const a0 = 'xxxxxxxx';\n"
        + "".join(f"const a{n + 1} = path.join(a{n}, a{n});\n" for n in range(40))
        + f"module.exports = {{ setupFiles: [{', '.join(f'a{n}' for n in range(41))}] }};",
        "const f = " + "(a = " * 3000 + "1" + ") => 1" * 3000 + ";\nmodule.exports = {};",
        "const c0 = {};\n"
        + "".join(f"const c{n + 1} = {{ ...c{n}, ...c{n} }};\n" for n in range(40))
        + "module.exports = { projects: [() => c40, c40], ...c40 };",
    ],
)
def test_a_hostile_config_is_read_in_bounded_time(text: str) -> None:
    start = time.monotonic()
    full({"jest.config.js": text, "vite.config.js": text})
    assert time.monotonic() - start < 10


def test_helpers_imported_from_their_packages_are_trusted() -> None:
    text = (
        "import { defineConfig, mergeConfig as merge } from 'vite';\n"
        "import * as path from 'node:path';\nimport { join } from 'path';\n"
        "const { resolve } = require('path');\nconst { a: [b = 1, ...c], ...d } = {};\n"
        "for (d.e of []) {}\n"
        "export default defineConfig({ test: { setupFiles: "
        "[join(__dirname, 'a.js'), path.join(__dirname, 'b.js'), resolve(__dirname, 'c.js')] } });"
    )
    found = full({"vite.config.js": text, "a.js": "", "b.js": "", "c.js": ""})
    assert found.files == {"a.js", "b.js", "c.js"}
    assert blocking(found) == []


@pytest.mark.parametrize(
    "call",
    ["npm -s it -- -c x.js", "npm -s sit -- -c x.js", "pnpm --silent recursive run test -c x.js"],
)
def test_a_flag_passed_by_a_form_the_scan_does_not_follow_blocks(call: str) -> None:
    found = full({"package.json": manifest(scripts={"test": "jest", "ci": call}), "x.js": ""})
    assert blocking(found) == [(ScanIssue.UNREAD_VALUE, "package.json", "--config")]


BASE_IMPORT = "import base from './vite.config.base.js';\nimport shared from './shared.js';\n"


@pytest.mark.parametrize("start", [BASE_IMPORT, "const base = { test: {} };\n"])
@pytest.mark.parametrize(
    "change",
    [
        "for (const c of [base]) c.test = shared;",
        "for (const c of [base]) Object.assign(c.test, shared);",
        "[base].forEach((c) => { c.test = shared; });",
        "const b = cond ? base : {}; b.test = shared;",
        "const b = base || {}; b.test = shared;",
        "const l = [base]; l[0].test = shared;",
        "const l = { base }; l.base.test = shared;",
        "const l = { x: base }; l.x.test = shared;",
        "const get = () => base; get().test = shared;",
        "function get() { return base; } get().test = shared;",
        "const g = { get() { return base; } }; g.get().test = shared;",
        "[1].map(() => base).forEach((c) => { c.test = shared; });",
        "new Patch(base);",
        "[base.test] = [shared];",
        "({ x: base.test } = { x: shared });",
        "base[key] = shared;",
        "base.extend(shared);",
        "const { test } = base; Object.assign(test, shared);",
        "const all = [...[base]]; all[0].test = shared;",
        "const copy = { ...base }; merge(copy.test, shared);",
        "const copy = { ...base }; const again = { ...copy }; merge(again.test, shared);",
        "patch({ ...base });",
        "const d = defineConfig(base); d.test = shared;",
        "const d = mergeConfig(base, {}); merge(d.test, shared);",
        "for (const c of [defineConfig(base)]) c.test = shared;",
        "patchAll({ projects: [base] });",
        "const { test } = { ...base }; merge(test, shared);",
        "const deep = () => " + "[" * 40 + "base" + "]" * 40 + ";",
        "".join(f"const f{n} = () => f{n + 1}();\n" for n in range(40)) + "const f40 = () => base;",
    ],
)
def test_an_object_something_may_change_is_not_read(start: str, change: str) -> None:
    text = f"{start}{change}\nexport default {{ ...base }};"
    tree = {"vite.config.base.js": "export default {};", "shared.js": HIDDEN, "hidden.js": ""}
    found = blocking(full({**tree, "vite.config.js": text}))
    assert (ScanIssue.UNREAD_MENTION, "vite.config.js", "test") in found


def test_a_change_through_a_type_assertion_is_seen() -> None:
    text = "const base = { test: {} };\n(base as any).test = shared;\nexport default { ...base };"
    assert (ScanIssue.UNREAD_MENTION, "vite.config.ts", "test") in blocking(
        full({"vite.config.ts": text})
    )


@pytest.mark.parametrize(
    "text",
    [
        "export default { ...base, build: base.build, x: f(base.server.port) };",
        "export default cond ? base : { ...base };",
        "const get = (m) => { return base; };\nexport default defineConfig(get);",
        "function get() { return base; }\nexport { get as default };",
        "export { base };\nexport default { ...(on && base) };",
        "const copy = { ...base, build: base.build };\nexport default defineConfig(copy);",
        "const one = defineConfig(base);\nconst two = mergeConfig(one, {});\nexport default two;",
        "module.exports = base;\nmodule.exports.base = '/x';",
        "module.exports.default = base;",
        "exports.default = base;",
    ],
)
def test_an_object_only_spread_or_exported_is_read(text: str) -> None:
    text = "const base = { base: '/', test: { setupFiles: ['./a.js'] } };\n" + text
    found = full({"vite.config.js": text, "a.js": ""})
    assert found.files == {"a.js"}
    assert blocking(found) == []


@pytest.mark.parametrize(
    ("name", "text"),
    [
        (
            "jest.config.js",
            "module.exports = { projects: Object.entries(load()).map(([k, v]) => ({ [k]: v })) };",
        ),
        (
            "vite.config.js",
            "const f = (x) => [{ test: { browser: x } }];\n"
            "export default { test: { projects: f(o) } };",
        ),
        (
            "vite.config.js",
            "const f = (x) => [{ test: { browser: { instances: [x] } } }];\n"
            "export default { test: { projects: f(o) } };",
        ),
        (
            "jest.config.js",
            "const c = {};\nfor (const x of [c]) fill(x);\n"
            "const f = () => [c];\nmodule.exports = { projects: f() };",
        ),
    ],
)
def test_a_returned_project_holding_what_it_was_given_blocks(name: str, text: str) -> None:
    assert (ScanIssue.UNREAD_VALUE, name, "projects") in blocking(full({name: text}))


def test_a_returned_project_with_its_browser_written_out_is_read() -> None:
    text = (
        "const f = () => [{ name: 'a', test: { browser: "
        "{ instances: [{ setupFiles: ['./a.js'] }] } } }];\n"
        "export default { test: { projects: f() } };"
    )
    found = full({"vite.config.js": text, "a.js": ""})
    assert found.files == {"a.js"}
    assert blocking(found) == []


def test_a_helper_from_typescripts_import_require_is_not_trusted() -> None:
    text = "import tools = require('./shared');\nexport default tools.mergeConfig({}, {});"
    assert (ScanIssue.UNREAD_MENTION, "vite.config.ts", "test") in blocking(
        full({"vite.config.ts": text, "shared.js": HIDDEN})
    )


@pytest.mark.parametrize(
    ("scripts", "file"),
    [
        ({"it": "mocha", "go": "npm run it -- extra/a.js"}, "extra/a.js"),
        ({"it": "mocha", "go": "yarn it extra/a.js"}, "extra/a.js"),
        ({"it": "mocha", "unit": "npm run it", "go": "npm run unit -- --require ./h.js"}, "h.js"),
    ],
)
def test_a_script_named_like_a_package_manager_command_is_followed(
    scripts: dict[str, str], file: str
) -> None:
    assert file in full({"package.json": manifest(scripts=scripts), file: ""}).files


def test_a_flag_reaching_a_form_the_scan_does_not_follow_blocks() -> None:
    scripts = {"test": "jest", "unit": "pnpm recursive test", "go": "npm run unit -- -c x.js"}
    assert blocking(full({"package.json": manifest(scripts=scripts), "x.js": ""})) == [
        (ScanIssue.UNREAD_VALUE, "package.json", "--config")
    ]


@pytest.mark.parametrize(
    "text",
    [
        "const a = { " + "b: 1, " * 10_000 + "};\n" + "module.exports = a;\n" * 5_000,
        "const f = () => { " + "x({ a: 1 }); " * 8_000 + "return [{ ...{}, b: 1 }]; };\n"
        "module.exports = { projects: [" + "f(), " * 240 + "] };",
        "const a = {};\n" + "const b = { ...a };\n" * 10_000 + "module.exports = { ...a };",
        "".join(f"const f{n} = () => f{n + 1}();\n" for n in range(5_000)) + "export default f0();",
    ],
)
def test_a_large_config_is_read_in_linear_time(text: str) -> None:
    start = time.monotonic()
    full({"vite.config.js": text})
    assert time.monotonic() - start < 10


def test_a_setup_list_a_function_shares_is_read() -> None:
    text = (
        "const s = ['./a.js'];\nconst f = () => [{ setupFiles: s }];\n"
        "module.exports = { projects: f() };"
    )
    found = full({"jest.config.js": text, "a.js": ""})
    assert found.files == {"a.js"}
    assert blocking(found) == []
