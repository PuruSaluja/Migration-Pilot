"""P2-15b (SPEC §11.2, D2): jest's own resolved config as a source of setup files.

The recorded cases in `tests/fixtures/show_config/` are real `npm test -- --showConfig` runs of
jest 29.7.0 in mpilot/node:22 with no network (`scripts/record-show-config.sh`); `<case>.paths`
is the base tree a host walk would list. Hostile and odd shapes are hand-written.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import pytest

from mpilot.policy import test_scan
from mpilot.policy.runner_config import (
    JEST_GLOBAL_KEYS,
    JEST_PROJECT_KEYS,
    MAX_ATTEMPTS,
    MAX_OUTPUT_BYTES,
    MAX_PROJECTS,
    ResolvedConfig,
    ShowConfigError,
    parse_jest_show_config,
)
from mpilot.policy.test_scan import SETUP_KEYS, ClassifierBuild, ScanIssue, build_classifier
from mpilot.testing.doubles import DictTree

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "show_config"
COMMIT = "a" * 40
CMD = "npm test -- --showConfig"
TEST_CMD = "npm test"


def recorded_paths(case: str) -> frozenset[str]:
    return frozenset((FIXTURES / f"{case}.paths").read_text().split())


def from_recording(case: str, paths: frozenset[str] | None = None) -> ResolvedConfig:
    return parse_jest_show_config(
        (FIXTURES / f"{case}.out").read_text(),
        recorded_paths(case) if paths is None else paths,
        command=TEST_CMD,
        exit_code=int((FIXTURES / f"{case}.exit").read_text()),
    )


def document(projects: list[Any], global_config: dict[str, Any] | None = None) -> str:
    """A jest document; a project without a rootDir gets the workspace."""
    rooted = [{"rootDir": "/workspace", **p} if isinstance(p, dict) else p for p in projects]
    return json.dumps(
        {"configs": rooted, "globalConfig": global_config or {}, "version": "29.7.0"}, indent=2
    )


def parse(text: str, *paths: str, exit_code: int = 0) -> ResolvedConfig:
    return parse_jest_show_config(text, frozenset(paths), command=TEST_CMD, exit_code=exit_code)


# ---------------------------------------------------------------- recorded runs


def test_recorded_exit_codes_are_what_the_cases_expect() -> None:
    codes = {p.stem: (p.read_text().strip()) for p in FIXTURES.glob("*.exit")}
    assert codes == {
        "dynamic": "0",
        "projects": "0",
        "preset": "0",
        "noise": "0",
        "broken": "1",
        "untracked": "0",
    }


def test_a_config_the_static_scan_cannot_read_is_resolved_by_jest() -> None:
    # setupFiles comes from fs.readdirSync, the config has a non-standard name passed with -c,
    # and every option that loads repo code is set.
    resolved = from_recording("dynamic")
    assert (resolved.runner, resolved.command, resolved.version) == ("jest", TEST_CMD, "29.7.0")
    assert resolved.warnings == ()
    assert resolved.files == {
        "setup/one.js",  # from readdirSync
        "setup/two.js",
        "tools/after-env.js",
        "tools/global-setup.js",
        "tools/global-teardown.js",
        "tools/env.js",
        "tools/snap-resolver.js",
        "tools/sequencer.js",
        "tools/transform.js",
        "tools/serializer.js",
        "tools/processor.js",
        "tools/reporter.js",
        "tools/filter.js",
    }  # moduleNameMapper's `<rootDir>/src/$1` is a pattern, not a file


#: The recorded `dynamic` config, at a name the static scan reads (its real name,
#: config/unit.jest.js passed with -c, is a static gap until P2-15c).
DYNAMIC_CONFIG = """
const fs = require('fs');
const path = require('path');
const dir = path.join(__dirname, 'setup');
module.exports = {
  setupFiles: fs.readdirSync(dir).map((f) => path.join(dir, f)),
  setupFilesAfterEnv: ['<rootDir>/tools/after-env.js'],
};
"""


def dynamic_files() -> dict[str, str]:
    files = dict.fromkeys(recorded_paths("dynamic"), "")
    return files | {"package.json": "{}", "jest.config.js": DYNAMIC_CONFIG}


def test_the_static_scan_alone_blocks_on_the_same_config_and_jest_waives_it() -> None:
    files = dynamic_files()
    static = build_classifier(DictTree(COMMIT, files))
    assert [(w.kind, w.key) for w in static.blocking] == [(ScanIssue.UNREAD_VALUE, "setupFiles")]
    assert not static.classifier.is_test_file("setup/one.js")
    resolved = from_recording("dynamic", frozenset(files))
    merged = build_classifier(DictTree(COMMIT, files), resolved=resolved, test_cmd=TEST_CMD)
    assert merged.blocking == ()
    assert merged.classifier.is_test_file("setup/one.js")
    assert merged.classifier.is_test_file("tools/filter.js")
    waived = [w for w in merged.warnings if w.waived_by]
    assert [(w.kind, w.waived_by) for w in waived] == [
        (ScanIssue.UNREAD_VALUE, "jest --showConfig")
    ]


def test_projects_give_every_project_and_drop_the_root_options_jest_ignores() -> None:
    resolved = from_recording("projects")
    # inline project, a config with a non-standard name, a glob over libs/*; with `projects`
    # set, jest ignores the root's own setupFiles (root-setup.js), so it is not here.
    assert resolved.files == {"unit-after.js", "packages/a/a-setup.js", "libs/b/b-global.js"}
    assert resolved.warnings == ()


def test_the_union_keeps_what_the_static_scan_found_and_jest_ignored() -> None:
    paths = recorded_paths("projects")
    files = dict.fromkeys(paths, "") | {
        "package.json": "{}",
        "jest.config.js": "module.exports = { setupFiles: ['<rootDir>/root-setup.js'] };",
    }
    build = build_classifier(
        DictTree(COMMIT, files), resolved=from_recording("projects"), test_cmd=TEST_CMD
    )
    assert build.classifier.is_test_file("root-setup.js")  # static only: stricter
    assert build.classifier.is_test_file("packages/a/a-setup.js")  # jest only


def test_a_local_preset_is_resolved() -> None:
    assert from_recording("preset").files == {"preset-after.js"}


def test_a_second_document_printed_by_the_config_makes_the_output_unreadable() -> None:
    with pytest.raises(ShowConfigError, match="found 2"):
        from_recording("noise")


def test_a_failed_run_is_refused_whatever_it_printed() -> None:
    with pytest.raises(ShowConfigError, match="exited with 1"):
        from_recording("broken")
    # the decoy the `noise` config prints, alone, from a run jest then refused
    decoy = json.dumps({"configs": [], "globalConfig": {}, "version": "0.0.0"}, indent=2)
    with pytest.raises(ShowConfigError, match="exited with 1"):
        parse(decoy, exit_code=1)


def test_a_loaded_file_missing_from_the_base_tree_blocks() -> None:
    resolved = from_recording("untracked")
    assert resolved.files == frozenset()
    [warning] = resolved.warnings
    assert (warning.kind, warning.path, warning.key, warning.blocking) == (
        ScanIssue.UNTRACKED,
        "build/setup.js",
        "setupFiles",
        True,
    )


# ---------------------------------------------------------------- the comparable form


def recorded_document(case: str) -> dict[str, Any]:
    text = (FIXTURES / f"{case}.out").read_text()
    data: dict[str, Any] = json.loads(text[text.index("\n{") + 1 :])
    return data


def test_a_jest_upgrade_alone_does_not_change_the_comparable_form() -> None:
    paths = recorded_paths("dynamic")
    base = recorded_document("dynamic")
    upgraded = json.loads(json.dumps(base))
    upgraded["version"] = "30.0.0"
    upgraded["globalConfig"]["seed"] += 1
    upgraded["globalConfig"]["maxWorkers"] += 3
    upgraded["globalConfig"]["testPathPatterns"] = upgraded["globalConfig"].pop("testPathPattern")
    project = upgraded["configs"][0]
    project["fakeTimers"] = {"enableGlobally": True}  # a renamed default
    project["testMatch"] = ["**/__tests__/**/*.?([mc])[jt]s?(x)"]  # jest 30's default
    project["cacheDirectory"] = "/cache/jest_other"
    project["testRunner"] = "/workspace/node_modules/.pnpm/jest-circus@30.0.0/x/runner.js"
    project["transform"].append(["^.+\\.ts$", "/workspace/node_modules/.pnpm/ts-jest@30/i.js", {}])
    assert (
        parse(json.dumps(base), *paths).comparable == parse(json.dumps(upgraded), *paths).comparable
    )


@pytest.mark.parametrize(
    ("key", "change"),
    [
        ("testPathIgnorePatterns", lambda v: [*v, "/slow/"]),
        ("roots", lambda v: ["/workspace/src"]),
        ("moduleNameMapper", lambda v: [*v, ["^x$", "/workspace/tools/stub.js"]]),
        ("moduleNameMapper", lambda v: [*v, ["\\.css$", "identity-obj-proxy"]]),
        # a test's own imports resolve through it (checked with jest 29.7: P2-15i)
        ("moduleDirectories", lambda v: [*v, "src"]),
        ("setupFiles", lambda v: [*v, "/workspace/setup/three.js"]),
        ("setupFiles", lambda v: v[:1]),
    ],
)
def test_a_change_to_what_runs_or_loads_changes_the_comparable_form(key: str, change: Any) -> None:
    paths = recorded_paths("dynamic") | {"setup/three.js", "tools/stub.js"}
    base = recorded_document("dynamic")
    changed = json.loads(json.dumps(base))
    changed["configs"][0][key] = change(changed["configs"][0][key])
    assert (
        parse(json.dumps(base), *paths).comparable != parse(json.dumps(changed), *paths).comparable
    )


def test_an_untracked_module_is_in_the_comparable_form() -> None:
    one = parse(document([{"setupFiles": ["/workspace/gen/a.js"]}]))
    other = parse(document([{"setupFiles": ["/workspace/gen/b.js"]}]))
    assert one.comparable != other.comparable


# ---------------------------------------------------------------- options read


def test_every_setup_key_is_read_from_projects() -> None:
    assert SETUP_KEYS <= JEST_PROJECT_KEYS
    shapes: dict[str, Any] = {
        "transform": [["^.+$", "/workspace/x.js", {}]],
        "setupFiles": ["/workspace/x.js"],
        "setupFilesAfterEnv": ["/workspace/x.js"],
        "snapshotSerializers": ["/workspace/x.js"],
        "haste": {"hasteImplModulePath": "/workspace/x.js"},
        "moduleNameMapper": [["^x$", "/workspace/x.js"]],
    }
    for key in sorted(JEST_PROJECT_KEYS):
        value = shapes.get(key, "/workspace/x.js")
        assert parse(document([{key: value}]), "x.js").files == {"x.js"}, key


def test_every_global_key_is_read() -> None:
    for key in sorted(JEST_GLOBAL_KEYS):
        value: Any = [["/workspace/x.js", {}]] if key == "reporters" else "/workspace/x.js"
        assert parse(document([{}], {key: value}), "x.js").files == {"x.js"}, key


def test_both_haste_module_paths_are_read() -> None:
    haste = {
        "hasteImplModulePath": "/workspace/a.js",
        "hasteMapModulePath": "/workspace/b.js",
        "computeSha1": False,
    }
    assert parse(document([{"haste": haste}]), "a.js", "b.js").files == {"a.js", "b.js"}


def test_module_name_mapper_targets_that_are_files_count_and_patterns_do_not() -> None:
    mapper = [
        ["^@/(.*)$", "/workspace/src/$1"],
        ["\\.css$", "/workspace/tools/style-stub.js"],
        ["^a$", ["/workspace/tools/a1.js", "/workspace/tools/a2.js"]],
        ["^gone$", "/workspace/tools/gone.js"],  # not in the tree: jest checks only on use
    ]
    resolved = parse(
        document([{"moduleNameMapper": mapper}]),
        "src/x.js",
        "tools/style-stub.js",
        "tools/a1.js",
        "tools/a2.js",
    )
    assert resolved.files == {"tools/style-stub.js", "tools/a1.js", "tools/a2.js"}
    assert resolved.warnings == ()


def test_other_options_are_not_read() -> None:
    text = document([{"testMatch": ["/workspace/a"], "roots": ["/workspace/a"]}])
    assert (parse(text, "a").files, parse(text).warnings) == (frozenset(), ())


@pytest.mark.parametrize(
    "module",
    [
        "/workspace/node_modules/jest-environment-node/build/index.js",
        "/workspace/node_modules/.pnpm/x@1/node_modules/x/index.js",
        "/workspace/packages/a/node_modules/x/index.js",
        "/workspace/.yarn/cache/x.zip/node_modules/x/index.js",
        "/workspace/.yarn/sdks/typescript/lib/tsserver.js",
        "/usr/local/lib/node_modules/x/index.js",
        "/workspacefoo/x.js",
        "/workspace/../etc/passwd",
        "/workspace",
        "/workspace/",
        "default",
        "jest-circus/runner",
    ],
)
def test_packages_and_paths_outside_the_workspace_are_not_repo_files(module: str) -> None:
    resolved = parse(document([{"setupFiles": [module]}]))
    assert (resolved.files, resolved.warnings) == (frozenset(), ())


def test_a_tracked_file_under_node_modules_is_a_repo_file() -> None:
    text = document([{"setupFiles": ["/workspace/vendor/node_modules/s.js"]}])
    assert parse(text, "vendor/node_modules/s.js").files == {"vendor/node_modules/s.js"}


def test_a_trailing_slash_on_the_workdir_changes_nothing() -> None:
    text = document([{"rootDir": "/w", "setupFiles": ["/w/x.js"]}])
    resolved = parse_jest_show_config(
        text, frozenset({"x.js"}), command=TEST_CMD, exit_code=0, workdir="/w/"
    )
    assert resolved.files == {"x.js"}


def test_dot_segments_are_normalized() -> None:
    text = document([{"setupFiles": ["/workspace/a/../b/./x.js"]}])
    assert parse(text, "b/x.js").files == {"b/x.js"}


def test_an_untracked_file_warns_once_however_many_projects_load_it() -> None:
    text = document([{"setupFiles": ["/workspace/gen.js"]}, {"setupFiles": ["/workspace/gen.js"]}])
    assert [w.path for w in parse(text).warnings] == ["gen.js"]


def test_an_untracked_path_that_is_not_a_plain_path_is_shown_quoted() -> None:
    [warning] = parse(document([{"setupFiles": ["/workspace/a\x00b.js"]}])).warnings
    assert warning.blocking
    assert warning.path.startswith("'a\\x00b.js")


def test_an_untracked_file_in_a_fixture_directory_still_blocks() -> None:
    [warning] = parse(document([{"setupFiles": ["/workspace/fixtures/gen.js"]}])).warnings
    assert warning.blocking


# ---------------------------------------------------------------- refused output


def test_single_line_noise_counts_as_a_second_document() -> None:
    noise = json.dumps({"configs": [{"rootDir": "/workspace"}], "globalConfig": {}, "version": "1"})
    with pytest.raises(ShowConfigError, match="found 2"):
        parse(noise + "\n" + document([{}]))


def test_a_document_starting_mid_line_is_not_read() -> None:
    decoy = json.dumps({"configs": [{"rootDir": "/workspace"}], "globalConfig": {}, "version": "1"})
    real = document([{"setupFiles": ["/workspace/s.js"]}])
    assert parse("{}" + decoy + "\n" + real, "s.js").files == {"s.js"}  # one document, not two
    with pytest.raises(ShowConfigError, match="found 0"):
        parse("{}" + decoy)


def test_npm_banner_and_other_lines_around_the_document_are_skipped() -> None:
    text = "\n> x@1.0.0 test\n> jest --showConfig\n\n{not json\n" + document(
        [{"setupFiles": ["/workspace/s.js"]}]
    )
    assert parse(text + "\nDone in 1.2s\n", "s.js").files == {"s.js"}


@pytest.mark.parametrize(
    "text",
    [
        "",
        "{}",
        '{"configs": {}, "globalConfig": {}, "version": "29"}',
        '{"configs": [], "globalConfig": [], "version": "29"}',
        '{"configs": [], "globalConfig": {}, "version": 29}',
        '{"configs": [], "globalConfig": {}}',
        "[" * 100_000,
        "{" + '"a":' * 100_000,
        "﻿" + document([{}]),  # a byte-order mark before the document
        "jest: " + document([{}]),  # a prefix on the same line
    ],
)
def test_output_that_is_not_one_jest_document_is_refused(text: str) -> None:
    with pytest.raises(ShowConfigError, match="found 0"):
        parse(text)


def test_a_document_without_projects_is_refused() -> None:
    with pytest.raises(ShowConfigError, match="no project"):
        parse(document([]))


@pytest.mark.parametrize("root", [None, 5, "/elsewhere", "/workspacefoo", "/workspace/../x"])
def test_a_project_rooted_outside_the_workspace_is_refused(root: object) -> None:
    project = {"setupFiles": ["/elsewhere/s.js"], "rootDir": root}
    if root is None:
        project.pop("rootDir")
        text = json.dumps({"configs": [project], "globalConfig": {}, "version": "29"})
    else:
        text = document([project])
    with pytest.raises(ShowConfigError, match="rootDir"):
        parse(text)


def test_junk_lines_are_capped_before_they_cost_time() -> None:
    junk = '{"a":[\n' * 40_000
    started = time.monotonic()
    with pytest.raises(ShowConfigError, match=f"more than {MAX_ATTEMPTS}"):
        parse(junk + document([{}]))
    assert time.monotonic() - started < 5


def test_deep_nesting_inside_a_document_never_crashes() -> None:
    text = '{"configs": [], "globalConfig": {"x": ' + "[" * 100_000 + "]" * 100_000 + "}, "
    text += '"version": "29"}'
    with pytest.raises(ShowConfigError):
        parse(text)


@pytest.mark.parametrize(
    "project",
    [
        {"setupFiles": 5},
        {"setupFiles": [5]},
        {"setupFiles": {"a": "/workspace/x.js"}},
        {"setupFiles": "/workspace/x.js"},
        {"testRunner": ["/workspace/x.js"]},
        {"transform": [["^.+$", 5, {}]]},
        {"transform": [["^.+$"]]},
        {"transform": ["/workspace/x.js"]},
        {"haste": "/workspace/x.js"},
        {"haste": {"hasteImplModulePath": 5}},
        {"moduleNameMapper": [["^x$"]]},
        {"moduleNameMapper": [["^x$", 5]]},
        {"moduleNameMapper": [["^x$", ["/workspace/x.js", 5]]]},
        {"moduleNameMapper": "/workspace/x.js"},
    ],
)
def test_a_shape_jest_does_not_print_is_refused(project: dict[str, Any]) -> None:
    with pytest.raises(ShowConfigError, match="unexpected"):
        parse(document([project]))


@pytest.mark.parametrize("reporters", [[[]], [[5, {}]], ["/workspace/x.js"], "/workspace/x.js"])
def test_a_global_reporter_with_an_odd_shape_is_refused(reporters: Any) -> None:
    with pytest.raises(ShowConfigError, match="unexpected"):
        parse(document([{}], {"reporters": reporters}))


def test_a_project_that_is_not_an_object_is_refused() -> None:
    with pytest.raises(ShowConfigError, match="not an object"):
        parse(document(["x"]))


def test_too_many_projects_are_refused() -> None:
    with pytest.raises(ShowConfigError, match=f"more than {MAX_PROJECTS}"):
        parse(document([{} for _ in range(MAX_PROJECTS + 1)]))


def test_oversized_output_is_refused_before_parsing() -> None:
    with pytest.raises(ShowConfigError, match="larger than"):
        parse("x" * (MAX_OUTPUT_BYTES + 1))


# ---------------------------------------------------------------- merging into the classifier


def merge(
    files: dict[str, str], resolved: ResolvedConfig, test_cmd: str | None = TEST_CMD
) -> ClassifierBuild:
    return build_classifier(DictTree(COMMIT, files), resolved=resolved, test_cmd=test_cmd)


DYNAMIC_TREE = {
    "package.json": "{}",
    "jest.config.js": "module.exports = { setupFiles: load() };",
    "vitest.config.ts": "export default { test: { setupFiles: load() } };",
    "s.js": "",
}


def jest_says(*files: str, untracked: bool = False) -> ResolvedConfig:
    modules = [f"/workspace/{f}" for f in files] + (["/workspace/g"] if untracked else [])
    return parse(document([{"setupFiles": modules}]), "s.js", *files)


def test_jest_waives_only_jest_config_findings() -> None:
    static = build_classifier(DictTree(COMMIT, DYNAMIC_TREE))
    assert sorted(w.path for w in static.blocking) == ["jest.config.js", "vitest.config.ts"]
    merged = merge(DYNAMIC_TREE, jest_says("s.js"))
    assert [w.path for w in merged.blocking] == ["vitest.config.ts"]  # vitest still blocks
    assert merged.classifier.is_test_file("s.js")
    [waived] = [w for w in merged.warnings if w.waived_by]
    assert (waived.path, waived.runner, waived.blocking) == ("jest.config.js", "jest", False)


@pytest.mark.parametrize("judged", [None, "npm test --workspace=packages/x", "npx jest"])
def test_the_waiver_holds_only_for_the_command_jest_resolved(judged: str | None) -> None:
    merged = merge(DYNAMIC_TREE, jest_says("s.js"), test_cmd=judged)
    assert sorted(w.path for w in merged.blocking) == ["jest.config.js", "vitest.config.ts"]
    assert merged.classifier.is_test_file("s.js")  # the files still count


def test_a_blocking_resolved_warning_waives_nothing_and_blocks() -> None:
    merged = merge(DYNAMIC_TREE, jest_says("s.js", untracked=True))
    assert sorted((w.kind, w.path) for w in merged.blocking) == [
        (ScanIssue.UNREAD_VALUE, "jest.config.js"),
        (ScanIssue.UNREAD_VALUE, "vitest.config.ts"),
        (ScanIssue.UNTRACKED, "g"),
    ]


def test_too_many_configs_is_never_waived(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(test_scan, "MAX_CONFIG_FILES", 2)
    files = {f"p{i}/jest.config.js": "module.exports = {};" for i in range(3)}
    assert [w.kind for w in merge(files, jest_says()).blocking] == [ScanIssue.TOO_MANY]


def test_a_repo_package_a_config_imports_is_read_so_the_waiver_holds() -> None:
    # P2-15f: the package's entry is read as a config module, so jest's answer stands in for
    # the unread setup value as for any other
    files = {
        "package.json": json.dumps({"name": "root", "workspaces": ["packages/*"]}),
        "packages/jest-base/package.json": json.dumps({"name": "@org/jest-base"}),
        "packages/jest-base/index.js": "module.exports = { setupFiles: ['./s.js'] };",
        "jest.config.js": "module.exports = { setupFiles: require('@org/jest-base').setupFiles };",
        "s.js": "",
    }
    merged = merge(files, jest_says("s.js"))
    assert merged.blocking == ()
    assert any(w.waived_by for w in merged.warnings)
    assert merged.classifier.is_test_config("packages/jest-base/index.js")


def test_nothing_is_waived_while_a_repo_package_a_config_imports_is_unread() -> None:
    files = {
        "package.json": json.dumps({"name": "root", "workspaces": ["packages/*"]}),
        "packages/jest-base/package.json": json.dumps(
            {"name": "@org/jest-base", "main": "dist/index.js"}  # built: not in the tree
        ),
        "jest.config.js": "module.exports = { setupFiles: require('@org/jest-base').setupFiles };",
        "s.js": "",
    }
    merged = merge(files, jest_says("s.js"))
    assert ScanIssue.WORKSPACE_IMPORT in {w.kind for w in merged.blocking}
    assert not any(w.waived_by for w in merged.warnings)


def test_an_unread_repo_package_in_a_fixture_does_not_stop_the_waiver() -> None:
    # a fixture's findings never block, so they do not refuse the waiver either
    files = {
        **DYNAMIC_TREE,
        "packages/b/package.json": json.dumps({"name": "@org/b", "main": "dist/i.js"}),
        "test/fixtures/app/jest.config.js": "module.exports = require('@org/b');",
    }
    files.pop("vitest.config.ts", None)
    merged = merge(files, jest_says("s.js"))
    assert merged.blocking == ()
    assert any(w.kind is ScanIssue.WORKSPACE_IMPORT and not w.blocking for w in merged.warnings)


def test_config_modules_too_far_away_are_never_waived() -> None:
    # jest prints no config modules, so it cannot stand in for the ones the scan did not reach
    files = {
        "jest.config.js": "module.exports = require('./cfg/a.js');",
        "cfg/a.js": "module.exports = require('./b.js');",
        "cfg/b.js": "module.exports = require('./c.js');",
        "cfg/c.js": "module.exports = { testPathIgnorePatterns: ['/slow/'] };",
    }
    assert [(w.kind, w.path) for w in merge(files, jest_says()).blocking] == [
        (ScanIssue.TOO_FAR, "cfg/b.js")
    ]


@pytest.mark.parametrize(
    ("config", "key"),
    [
        ("module.exports = { preset: path.join(__dirname, pick()) };", "preset"),
        ("module.exports = { rootDir: pick(), setupFiles: ['<rootDir>/s.js'] };", "rootDir"),
        ("module.exports = require(`./cfg/${pick()}.js`);", "import"),
    ],
)
def test_unread_config_modules_and_roots_are_never_waived(config: str, key: str) -> None:
    files = {"jest.config.js": "const path = require('path');\n" + config, "s.js": ""}
    assert [(w.kind, w.key) for w in merge(files, jest_says("s.js")).blocking] == [
        (ScanIssue.UNREAD_VALUE, key)
    ]


def test_an_unreadable_config_is_never_waived() -> None:
    files = {"package.json": "{not json", "s.js": ""}
    assert [w.kind for w in merge(files, jest_says("s.js")).blocking] == [ScanIssue.UNREADABLE]


def test_package_json_jest_section_and_followed_modules_count_as_jest() -> None:
    tree = DictTree(
        COMMIT,
        {
            "package.json": json.dumps({"jest": {"preset": "./base.js"}}),
            "base.js": "module.exports = { setupFiles: load() };",
            "jest.config.js": "module.exports = { preset: './base.js', globalSetup: f() };",
        },
    )
    static = build_classifier(tree)
    assert {(w.path, w.runner) for w in static.blocking} == {
        ("base.js", "jest"),
        ("jest.config.js", "jest"),
    }
    assert build_classifier(tree, resolved=jest_says(), test_cmd=TEST_CMD).blocking == ()


def test_a_module_both_runners_load_is_not_waived() -> None:
    files = {
        "jest.config.js": "const b = require('./shared.js'); module.exports = b;",
        "vitest.config.mjs": "import b from './shared.js'; export default b;",
        "shared.js": "module.exports = { setupFiles: load() };",
    }
    static = build_classifier(DictTree(COMMIT, files))
    assert [(w.path, w.runner) for w in static.blocking] == [("shared.js", None)]
    assert [w.path for w in merge(files, jest_says()).blocking] == ["shared.js"]


def test_without_a_resolved_config_nothing_changes() -> None:
    tree = DictTree(COMMIT, DYNAMIC_TREE)
    assert build_classifier(tree) == build_classifier(tree, resolved=None, test_cmd=TEST_CMD)


@pytest.mark.parametrize("where", ["config", "package.json"])
def test_a_preset_naming_a_package_of_this_repo_is_read_or_stops_the_waiver(where: str) -> None:
    files = {
        "package.json": json.dumps({"name": "root"}),
        "packages/jest-base/package.json": json.dumps({"name": "@org/jest-base"}),
        "packages/jest-base/jest-preset.js": "module.exports = { setupFiles: ['./s.js'] };",
        "jest.config.js": "module.exports = { setupFiles: load() };",
        "s.js": "",
    }
    if where == "config":
        files["jest.config.js"] = (
            "module.exports = { preset: '@org/jest-base', setupFiles: load() };"
        )
    else:
        files["package.json"] = json.dumps({"name": "root", "jest": {"preset": "@org/jest-base"}})
    # the preset's `jest-preset.js` is read (P2-15f), so the waiver holds
    assert merge(files, jest_says("s.js")).blocking == ()
    # with no `jest-preset` in the tree it cannot be read: it blocks, and nothing is waived
    del files["packages/jest-base/jest-preset.js"]
    merged = merge(files, jest_says("s.js"))
    blocking = sorted((w.kind, w.path) for w in merged.blocking)
    assert (
        ScanIssue.WORKSPACE_IMPORT,
        "package.json" if where != "config" else "jest.config.js",
    ) in blocking
    assert not any(w.waived_by for w in merged.warnings)
    # a preset from npm is not this repo's code: the waiver holds
    files["packages/jest-base/package.json"] = json.dumps({"name": "@org/other"})
    assert merge(files, jest_says("s.js")).blocking == ()
