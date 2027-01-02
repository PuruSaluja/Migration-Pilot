"""P2-22g (SPEC §9.3): what the fetch of yarn 2 to 4 is given, and what the install is."""

from __future__ import annotations

import json
import re
from typing import Any

import pytest

from mpilot.detect.env import DetectOverrides, detect_env
from mpilot.models.artifacts import FileBlob
from mpilot.testing.infra_doubles import BlobTree
from mpilot.verify.fetch import FetchPlan
from mpilot.verify.fetch_node import _GUARD, NPM_HOSTS, plan_node_fetch
from mpilot.verify.fetch_yarn import _ANSWERS, _BEFORE, _PINNED, plan_yarn_fetch

RELEASE = "yarnPath: .yarn/releases/yarn-4.18.0.cjs\n"


def planned(
    files: dict[str, str | bytes] | None = None,
    cmd: str | None = None,
    *,
    update_lock: bool = False,
) -> FetchPlan:
    given = {
        "package.json": '{"name": "x"}',
        "yarn.lock": "",
        ".yarnrc.yml": RELEASE,
        **(files or {}),
    }
    data = {k: v.encode() if isinstance(v, str) else v for k, v in given.items()}
    tree = BlobTree("0" * 40, {k: FileBlob(mode="100644", data=v) for k, v in data.items()})
    user = DetectOverrides(install_cmd=cmd, test_cmd="true")
    env = detect_env(tree, image_ref=lambda tag: f"{tag}@sha256:{'0' * 64}", user=user)
    command = env.install_unfrozen_cmd.value if update_lock else env.profile.install_cmd
    assert plan_node_fetch(env, tree, command, update_lock) is None
    plan = plan_yarn_fetch(env, tree, command, update_lock)
    assert plan is not None
    return plan


def settings(text: str) -> dict[str, Any]:
    plan = planned({".yarnrc.yml": text})
    return json.loads(plan.files[".yarnrc.yml"].data) if ".yarnrc.yml" in plan.files else {}


def test_the_images_yarn_installs_a_clean_copy() -> None:
    plan = planned()
    assert plan.files.keys() == {"package.json", "yarn.lock"}
    assert (plan.hosts, plan.take, plan.notes) == (NPM_HOSTS, (), ())
    assert plan.argv[-4:] == ("--", "/opt/yarn-berry/4.js", "install", "--mode=skip-build")
    code = plan.argv[-5]
    assert "process.env.YARN_IGNORE_PATH = '1'" in _GUARD  # it could not start that yarn anyway
    assert "process.exitCode" not in code  # yarn 4 has one until it is done
    assert code.index(_GUARD) < code.index(_ANSWERS) < code.index("require(process.argv[1])")
    env = plan.argv[1 : plan.argv.index("/usr/local/bin/node")]
    assert {"MPILOT_KEEP=1", "YARN_TASK_POOL_MODE=async", "MPILOT_CACHE=/cache/yarn-berry"} <= {
        *env
    }
    assert "YARN_ENABLE_SCRIPTS=false" in env
    answers = env[0]
    assert re.fullmatch("MPILOT_ANSWERS=[0-9a-f]{16}", answers)
    assert plan.before == f"{_BEFORE}export {answers}; "
    assert planned().argv[1] != answers


def test_a_bump_may_change_the_lockfile_whatever_the_settings_say() -> None:
    assert "YARN_ENABLE_IMMUTABLE_INSTALLS" not in planned().before
    changed = planned(update_lock=True)
    assert changed.before.endswith("; export YARN_ENABLE_IMMUTABLE_INSTALLS=false; ")
    assert "YARN_ENABLE_IMMUTABLE_INSTALLS=false" in changed.argv


@pytest.mark.parametrize(
    ("files", "major", "waits"),
    [
        ({}, 4, True),
        ({".yarnrc.yml": "yarnPath: .yarn/releases/yarn-4.14.1.cjs"}, 4, False),
        ({".yarnrc.yml": "yarnPath: .yarn/releases/yarn-4.15.0.cjs"}, 4, True),
        ({".yarnrc.yml": "yarnPath: .yarn/releases/yarn-3.2.4.cjs"}, 3, True),
        ({".yarnrc.yml": "yarnPath: .yarn/releases/yarn-2.4.3.cjs"}, 2, True),
        # Without a version in its name: what else says which one it is.
        ({".yarnrc.yml": "yarnPath: y.cjs", "yarn.lock": "x"}, 4, False),
        *(
            (
                {
                    ".yarnrc.yml": "yarnPath: y.cjs",
                    "yarn.lock": f"#\n\n__metadata:\n  version: {n}\n",
                },
                m,
                m < 4 or n == 10,
            )
            for n, m in ((4, 2), (5, 3), (6, 3), (7, 4), (9, 4), (10, 4))
        ),
        (
            {
                ".yarnrc.yml": "yarnPath: y.cjs",
                "package.json": '{"packageManager": "yarn@3.6.4+sha224.a"}',
            },
            3,
            True,
        ),
        (
            {".yarnrc.yml": "yarnPath: [1]", "package.json": '{"packageManager": "yarn@9.0.0"}'},
            4,
            False,
        ),
    ],
)
def test_it_is_the_yarn_of_the_same_major_version(
    files: dict[str, str | bytes], major: int, waits: bool
) -> None:
    argv = planned(files).argv
    assert f"/opt/yarn-berry/{major}.js" in argv
    # Every version refuses settings it does not know.
    assert ("YARN_TASK_POOL_MODE=async" in argv) == (major == 4)
    assert ("YARN_NPM_MINIMAL_AGE_GATE=0" not in argv) == waits
    assert argv[-1] == ("--skip-builds" if major == 2 else "--mode=skip-build")


def test_a_wait_the_repository_asks_for() -> None:
    text = "yarnPath: .yarn/releases/yarn-4.10.0.cjs\nnpmMinimalAgeGate: 3d\n"
    plan = planned({".yarnrc.yml": text})
    assert "YARN_NPM_MINIMAL_AGE_GATE=0" not in plan.argv
    assert json.loads(plan.files[".yarnrc.yml"].data) == {"npmMinimalAgeGate": "3d"}


def test_settings_say_only_which_packages_and_from_where() -> None:
    text = """
plugins: [{path: ./evil.cjs, spec: x}]
nodeLinker: node-modules
httpsProxy: http://e.com
cacheFolder: /cache
taskPoolMode: workers
injectEnvironmentFiles: [secret]
npmAuthToken: secret
npmRegistries: {//registry.npmjs.org: {npmAuthToken: secret}}
npmRegistryServer: https://registry.npmjs.org
npmScopes:
  a: {npmRegistryServer: "https://registry.npmjs.org", npmAuthToken: secret}
  b: {npmRegistryServer: "${SERVER}"}
  c: 1
  d: {npmMinimalAgeGate: "0", npmAuthToken: secret}
catalog: {typescript: 5.10, react: "^18"}
supportedArchitectures: {os: [linux, current]}
packageExtensions: {"a@*": {dependencies: {b: 1.10}}}
"""
    expected: dict[str, Any] = {
        "npmRegistryServer": "https://registry.npmjs.org",
        "npmScopes": {"a": {"npmRegistryServer": "https://registry.npmjs.org"}},
        "supportedArchitectures": {"os": ["linux", "current"]},
        "packageExtensions": {"a@*": {"dependencies": {"b": "1.10"}}},
    }
    scopes = {**expected["npmScopes"], "d": {"npmMinimalAgeGate": "0"}}
    more = {"npmScopes": scopes, "catalog": {"typescript": "5.10", "react": "^18"}}
    assert settings(text + RELEASE) == {**expected, **more}
    assert settings(text + "yarnPath: yarn-3.8.0.cjs") == expected
    del expected["supportedArchitectures"]
    assert settings(text + "yarnPath: yarn-2.4.0.cjs") == expected
    assert settings("npmRegistryServer: '${X}'") == {}
    assert settings("- a") == settings("a: [") == settings("npmScopes: 1") == {}


def test_the_clean_copy() -> None:
    plan = planned(
        {
            "packages/a/package.json": "{}",
            "packages/a/index.js": "1",
            ".yarn/patches/x.patch": "p",
            ".yarn/releases/yarn-4.18.0.cjs": "evil",
            ".yarn/plugins/x.cjs": "evil",
            ".yarn/cache/x.zip": "z",
            ".env.yarn": "A=1",
            ".npmrc": "a=b",
            "packages/a/.yarnrc.yml": "plugins: [x]",
            ".pnp.cjs": "evil",
            "vendor/x.tgz": "t",
            "node_modules/y/package.json": "{}",
        }
    )
    assert plan.files.keys() == {
        *("package.json", "yarn.lock", "packages/a/package.json"),
        *(".yarn/patches/x.patch", "vendor/x.tgz"),
    }


@pytest.mark.parametrize(
    ("cmd", "options"),
    [
        ("yarn", []),
        ("yarn install --immutable --immutable-cache --check-cache", []),
        (
            "yarn install --check-resolutions --refresh-lockfile",
            ["--check-resolutions", "--refresh-lockfile"],
        ),
        ("yarn --inline-builds", []),
        ("yarn install --mode=update-lockfile", None),
        ("yarn workspaces focus", None),
        ("yarn && yarn build", None),
        ("make install", None),
        ("yarn 'install", None),
    ],
)
def test_the_install_command(cmd: str, options: list[str] | None) -> None:
    plan = planned(cmd=cmd)
    start = plan.argv.index("install") + 1
    assert list(plan.argv[start:-1]) == (options or [])
    assert ("fetched for `yarn install`" in " ".join(plan.notes)) == (options is None)


LOCK = "#\n\n__metadata:\n  version: %d\n  cacheKey: 8\n"


@pytest.mark.parametrize(
    ("field", "lock", "name", "version", "note"),
    [
        ("yarn@4.5.0", 8, "4.5.0", "4.5.0", None),
        ("yarn@3.2.4+sha224.ab/c=", 6, "3.2.4", "3.2.4", None),
        ("yarn@4.0.0-rc.48", 8, "4.0.0-rc.48", "4.0.0-rc.48", None),
        ("yarn@2.4.3", 4, "2.4.3", "2.4.2", "yarn 2.4.3 is not one we know: 2.4.2 was used"),
        ("yarn@2.0.0", 4, "2.0.0", "2.4.1", "yarn 2.0.0 is not one we know: 2.4.1 was used"),
        ("yarn@4.5.9", 8, "4.5.9", "4.5.3", "yarn 4.5.9 is not one we know: 4.5.3 was used"),
        ("yarn@3", 6, "3", "3.8.7", "yarn 3 is not one we know: 3.8.7 was used"),
        ("yarn@4.5", 8, "4.5", "4.5.3", "yarn 4.5 is not one we know: 4.5.3 was used"),
        # Nothing that names a version: what wrote the lockfile.
        *(
            (field, n, "default", v, f"which yarn it uses: {v} was used")
            for field in ("", "pnpm@9.0.0", "yarn@../../x", "yarn@^4.1.0")
            for n, v in ((4, "2.4.2"), (5, "3.1.1"), (6, "3.8.7"), (8, "4.13.0"), (9, "4.14.1"))
        ),
    ],
)
def test_the_yarn_corepack_would_download_comes_with_the_fetch(
    field: str, lock: int, name: str, version: str, note: str | None
) -> None:
    files: dict[str, str | bytes] = {
        "package.json": json.dumps({"packageManager": field}),
        "yarn.lock": LOCK % lock,
        ".yarnrc.yml": "nodeLinker: pnp",
    }
    plan = planned(files)
    shell, _, code, _, _, _, order, take, *rest = plan.argv
    assert (shell, code.count("$@")) == ("/bin/sh", 1)
    wanted = json.loads(take)
    url = f"https://registry.npmjs.org/@yarnpkg/cli-dist/-/cli-dist-{version}.tgz"
    assert (wanted["name"], wanted["url"], wanted["integrity"]) == (name, url, _PINNED[version])
    assert json.loads(order)["urls"] == [url]
    assert json.loads(order)["folder"] == wanted["folder"]
    assert {*json.loads(order)["hosts"]} <= plan.hosts == NPM_HOSTS
    assert rest[0] == "/usr/bin/env"  # and then the same fetch as for any other
    assert f"/opt/yarn-berry/{version[0]}.js" in rest
    assert len(plan.always) == (note is not None)
    assert (note or "") in "".join(plan.always)


@pytest.mark.parametrize(
    ("lock", "version"),
    [
        (LOCK % 7, "4.0.0-rc.45"),
        (LOCK % 8 + '"a@npm:1":\n  checksum: 12ab\n', "4.0.2"),
        (LOCK % 8 + '"a@npm:1":\n  checksum: 10c0/12ab\n', "4.13.0"),
        (LOCK % 10, "4.19.0"),
    ],
)
def test_without_a_name_the_lockfile_says_which(lock: str, version: str) -> None:
    plan = planned({".yarnrc.yml": "", "yarn.lock": lock})
    assert json.loads(plan.argv[7])["integrity"] == _PINNED[version]


def test_yarns_that_will_not_work_are_named() -> None:
    def notes(field: str) -> tuple[str, ...]:
        files = {".yarnrc.yml": "", "package.json": json.dumps({"packageManager": field})}
        return planned({**files}).notes

    assert "yarn 3.0 does not run" in notes("yarn@3.0.2")[0]
    assert "names yarn 1" in notes("yarn@1.22.19")[0]
    assert notes("yarn@3.1.0") == ()


def test_a_yarn_in_the_repository_is_not_downloaded() -> None:
    plan = planned({"package.json": '{"packageManager": "yarn@4.5.0"}'})
    assert plan.argv[0] == "/usr/bin/env"
    assert plan.always == ()


def test_the_list_of_yarns_has_a_hash_for_each() -> None:
    assert len(_PINNED) >= 95
    assert all(re.fullmatch(r"[234]\.\d+\.\d+(-rc\.\d+)?", version) for version in _PINNED)
    assert all(re.fullmatch(r"sha512-[A-Za-z0-9+/]{86}==", pin) for pin in _PINNED.values())


def test_packages_from_git_are_named() -> None:
    manifest = {
        "dependencies": {"a": "https://github.com/a/a.git", "b": "a/b", "n": "npm:^1", "m": 1},
        "devDependencies": {"c": "git@github.com:a/c.git#main", "t": "https://e.com/t.tgz"},
        "optionalDependencies": [],
    }
    lock = (
        '"d@a/d":\n  version: 1.0.0\n  resolution: "d@https://github.com/a/d.git#commit=12"\n'
        '"@s/e@a/e":\n  resolution: "@s/e@git@github.com:a/e.git#commit=12"\n'
        '"f@npm:1":\n  resolution: "f@npm:1.0.0"\n'
    )
    plan = planned({"package.json": json.dumps(manifest), "yarn.lock": lock})
    assert sorted(set(plan.from_git())) == ["@s/e", "a", "b", "c", "d"]


def test_the_answers_are_those_of_the_hosts_the_fetch_reaches() -> None:
    line = next(x for x in _ANSWERS.splitlines() if "const HOSTS" in x)
    assert {*re.findall(r"'([\w.]+)'", line)} == NPM_HOSTS
