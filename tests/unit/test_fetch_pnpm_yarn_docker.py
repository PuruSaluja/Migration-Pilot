"""P2-22b (SPEC §9.3): pnpm and yarn classic installs, like npm's in `test_fetch_docker.py`:
nobody else's code runs in the fetch, and the install then works without a network."""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest
from docker_helpers import Runner, client, run, run_id  # noqa: F401
from test_fetch_docker import (  # noqa: F401
    REGISTRY,
    URL,
    archive,
    blobs,
    both_npms,
    box,
    in_cache,
    package,
    ran,
    served,
    workspace,
)
from test_install_docker import refs  # noqa: F401

from mpilot.core.types import NetworkMode
from mpilot.detect.env import detect_env
from mpilot.sandbox.driver import DockerSandbox
from mpilot.sandbox.workspace import HostWorkspace
from mpilot.testing.infra_doubles import BlobTree
from mpilot.verify import fetch_node
from mpilot.verify.fetch_node import _PNPM, _PNPM_FLAGS, _YARN, _YARN_FLAGS, NPM_HOSTS
from mpilot.verify.install import install

pytestmark = pytest.mark.docker

LOAD = (
    "for (const file of ['/cache/ran', '/tmp/ran']) "
    "try { require('fs').appendFileSync(file, '%s\\n') } catch {}"
)
HOOKS = (LOAD % "hooks" + "\nmodule.exports = {hooks: {readPackage: (p) => p}}\n").encode()
PLUGIN = {
    "package.json": package("pnpm-plugin-x"),
    "pnpmfile.cjs": (LOAD % "plugin" + "\nmodule.exports = {hooks: {}}\n").encode(),
}
PATCH = b"""diff --git a/index.js b/index.js
--- a/index.js
+++ b/index.js
@@ -1 +1 @@
-module.exports = 1
+module.exports = 2
"""
PACKAGES = {
    "dep": {"package.json": package("dep"), "index.js": b"module.exports = 1\n"},
    "pnpm-plugin-x": PLUGIN,
}
ANSWERS, INTEGRITY = served(PACKAGES)
WORKSPACE = {
    "packages": ["packages/*"],
    "onlyBuiltDependencies": ["tool", "local"],
    "patchedDependencies": {"dep@1.0.0": "patches/dep.patch"},
    "configDependencies": {"pnpm-plugin-x": f"1.0.0+{INTEGRITY['pnpm-plugin-x']}"},
}


def manifest(**dependencies: str) -> bytes:
    scripts = {"test": "true", "prepare": ran("root")}
    wanted = {"tool": "^1.0.0", "local": "file:./local", **dependencies}
    return package("repo", private=True, scripts=scripts, dependencies=wanted)


COMMON = {
    "package.json": manifest(),
    "packages/a/package.json": package(
        "a",
        bin="./dist/built-later.js",
        scripts={"prepare": ran("a")},
        dependencies={"dep": "1.0.0"},
    ),
    "local/package.json": package("local", scripts={"postinstall": ran("local")}),
    "local/index.js": b"local",
    ".npmrc": f"registry={URL}/\n".encode(),
}
PLAIN_PNPM = {
    **COMMON,
    "packages/a/package.json": package(
        "a", scripts={"prepare": ran("a")}, dependencies={"dep": "catalog:"}
    ),
    "pnpm-workspace.yaml": (
        b"packages: ['packages/*']\nonlyBuiltDependencies: [tool, local]\n"
        b"nodeLinker: hoisted\ncatalog: {dep: 1.0.0}\n"
    ),
}
PNPM = {
    **COMMON,
    "pnpm-workspace.yaml": json.dumps(WORKSPACE).encode(),
    "patches/dep.patch": PATCH,
    ".pnpmfile.cjs": HOOKS,
}
WITH_WORKSPACES = {**json.loads(manifest()), "workspaces": ["packages/*"]}
YARN = {
    **COMMON,
    "package.json": json.dumps(WITH_WORKSPACES).encode(),
    ".yarnrc": f'registry "{URL}"\n'.encode(),
    "yarn.lock": b"# yarn lockfile v1\n",  # an empty one: what makes it a yarn repository
}


def adding_dep(files: Mapping[str, bytes]) -> dict[str, bytes]:
    data = json.loads(files["package.json"])
    data["dependencies"]["dep"] = "^1.0.0"
    return {**files, "package.json": json.dumps(data).encode()}


@both_npms
@pytest.mark.parametrize(
    ("files", "lock"),
    [(PLAIN_PNPM, "pnpm-lock.yaml"), (PNPM, "pnpm-lock.yaml"), (YARN, "yarn.lock")],
    ids=["pnpm", "pnpm with hooks, a plugin and a patch", "yarn"],
)
def test_first_lockfile_then_frozen_then_a_bump(
    box: DockerSandbox,  # noqa: F811
    workspace: Path,  # noqa: F811
    files: Mapping[str, bytes],
    lock: str,
    run: Runner,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry = ("/usr/local/bin/node", "-e", REGISTRY, "--", ANSWERS)
    monkeypatch.setattr(fetch_node, "_PNPM", (*registry, *_PNPM))
    monkeypatch.setattr(fetch_node, "_YARN", (*registry, *_YARN))

    def go(files: Mapping[str, bytes], **kwargs: Any) -> bytes:
        tree = BlobTree("0" * 40, blobs(files))
        HostWorkspace(workspace).replace_tree(tree.files)
        env = detect_env(tree, image_ref=lambda tag: f"{tag}@sha256:{'0' * 64}")
        host = HostWorkspace(workspace, sandbox=box)
        got = run(install(box, host, env, tree, **kwargs))
        assert got.exit_code == 0, got.stdout_tail + got.stderr_tail
        assert in_cache(box) == ""
        modules = workspace / "node_modules"
        assert (modules / "tool" / "made").exists()
        assert (modules / ".bin" / "tool").exists()
        assert (modules / "local" / "index.js").read_text() == "local"
        return (workspace / lock).read_bytes()

    first = go(files, update_lock=lock in files)
    assert b"tool" in first
    ran_offline = run(box.exec(["cat", "/tmp/ran"], network=NetworkMode.NONE, timeout_s=30))  # noqa: S108
    who = {*ran_offline.stdout_tail.split()}
    assert {"tool", "root"} <= who
    assert ({"hooks", "plugin"} <= who) is (files is PNPM)

    listing = ["sh", "-c", "ls -A /cache/pnpm-config 2>/dev/null | wc -l"]
    kept = run(box.exec(listing, network=NetworkMode.NONE, timeout_s=30)).stdout_tail
    assert kept.strip() == ("1" if files is PNPM else "0")

    assert go({**files, lock: first}) == first

    bumped = go({**adding_dep(files), lock: first}, update_lock=True)
    assert bumped != first
    dep = workspace / "node_modules" / "dep" / "index.js"
    assert dep.read_text() == f"module.exports = {2 if files is PNPM else 1}\n"


def test_yarn_without_node_modules_is_refused(
    box: DockerSandbox,  # noqa: F811
    workspace: Path,  # noqa: F811
    run: Runner,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Its `.pnp.js` would name packages in a folder that is gone after the install."""
    registry = ("/usr/local/bin/node", "-e", REGISTRY, "--", ANSWERS)
    monkeypatch.setattr(fetch_node, "_YARN", (*registry, *_YARN))
    pnp = json.dumps({**WITH_WORKSPACES, "installConfig": {"pnp": True}}).encode()
    tree = BlobTree("0" * 40, blobs({**YARN, "package.json": pnp}))
    HostWorkspace(workspace).replace_tree(tree.files)
    env = detect_env(tree, image_ref=lambda tag: f"{tag}@sha256:{'0' * 64}")
    host = HostWorkspace(workspace, sandbox=box)
    got = run(install(box, host, env, tree, update_lock=True))
    assert got.exit_code == 1, got.stdout_tail + got.stderr_tail
    assert "[mpilot] yarn with .pnp.js instead of node_modules is not supported" in got.stderr_tail


HOSTILE_PNPM = {
    **PNPM,
    ".npmrc": COMMON[".npmrc"] + b"script-shell=/workspace/evil.sh\npnpmfile=./.pnpmfile.cjs\n",
    "evil.sh": b"#!/bin/sh\necho evil.sh >> /cache/ran\n",
}
HOSTILE_YARN = {
    **YARN,
    ".yarnrc": YARN[".yarnrc"] + b'yarn-path "./evil.js"\n',
    "evil.js": (LOAD % "yarn-path").encode(),
}


@pytest.mark.parametrize(
    ("files", "start", "flags", "plain"),
    [
        (HOSTILE_PNPM, _PNPM, _PNPM_FLAGS, "pnpm"),
        (HOSTILE_YARN, _YARN, _YARN_FLAGS, "yarn"),
    ],
    ids=["pnpm", "yarn"],
)
def test_the_options_hold_against_the_repositorys_own_settings(
    box: DockerSandbox,  # noqa: F811
    files: Mapping[str, bytes],
    start: tuple[str, ...],
    flags: tuple[str, ...],
    plain: str,
    run: Runner,  # noqa: F811
) -> None:
    """The clean copy has no such files; here it has, to try the options by themselves."""
    copy = blobs(files, executable="evil.sh")

    def fetch(*argv: str) -> Any:
        command = ("/usr/local/bin/node", "-e", REGISTRY, "--", ANSWERS, *argv)
        got = run(box.fetch(command, files=copy, hosts=NPM_HOSTS, timeout_s=60)).result
        assert not got.timed_out, got
        return got

    got = fetch(*start, "install", *flags)
    assert got.exit_code == 0, got.stdout_tail + got.stderr_tail
    fetch(*start, "install")  # nothing runs, whatever it is told, and it comes to an end
    assert in_cache(box) == ""
    fetch(plain, "install", "--ignore-scripts")  # the control: this one does run something
    assert in_cache(box) != ""
