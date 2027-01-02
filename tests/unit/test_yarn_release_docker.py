"""P2-22j (SPEC §9.3): repositories that have corepack download their yarn. The fetch gets that
release, and the `yarn` of the image starts it for the install and for every later command."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import docker
import pytest
from docker_helpers import Runner, client, make_spec, run, run_id  # noqa: F401
from test_fetch_docker import blobs, box, in_cache, package, workspace  # noqa: F401
from test_fetch_yarn_docker import COMMON, STAND_IN, said, with_stub
from test_install_docker import driver_for, refs  # noqa: F401

from mpilot.core.types import RunId
from mpilot.detect.env import detect_env
from mpilot.sandbox.cache import cache_key
from mpilot.sandbox.driver import DockerSandbox
from mpilot.sandbox.network import system_resolve
from mpilot.sandbox.workspace import HostWorkspace
from mpilot.testing.infra_doubles import BlobTree
from mpilot.verify import fetch_yarn
from mpilot.verify.fetch_yarn import _asked, _read_settings
from mpilot.verify.install import InstallResult, install

pytestmark = pytest.mark.docker

#: A package like that of npm, made of the image's yarn; the same bytes each time.
PACK = (
    "mkdir -p /tmp/p/package/bin && cp /opt/yarn-berry/MAJOR.js /tmp/p/package/bin/yarn.js && "
    "tar -C /tmp/p --sort=name --mtime=@0 --owner=0 --group=0 --numeric-owner --mode=u=rwX "
    "-c package/bin/yarn.js | gzip -n"
)
#: In place of `node_get.js`.
GET = """
const order = JSON.parse(process.argv[1]);
const fs = require('fs');
fs.mkdirSync(order.folder, {recursive: true});
const data = require('child_process').execFileSync('sh', ['-c', PACK], {maxBuffer: 1e8});
const sha256 = require('crypto').createHash('sha256').update(data).digest('hex');
fs.writeFileSync(`${order.folder}/${sha256}`, data);
fs.writeFileSync(order.list, JSON.stringify({[order.urls[0]]: {status: 200, sha256}}));
"""


def detected(files: Mapping[str, bytes]) -> tuple[BlobTree, Any]:
    tree = BlobTree("0" * 40, blobs(files))
    return tree, detect_env(tree, image_ref=lambda tag: f"{tag}@sha256:{'0' * 64}")


def installed(
    sandbox: DockerSandbox, root: Path, files: Mapping[str, bytes], runner: Runner, **kw: Any
) -> InstallResult:
    tree, env = detected(files)
    HostWorkspace(root).replace_tree(tree.files)
    return runner(install(sandbox, HostWorkspace(root, sandbox=sandbox), env, tree, **kw))


@pytest.mark.parametrize(
    ("box", "version", "linker"),
    [
        ("node:18", "2.4.2", "node-modules"),
        ("node:22", "3.8.7", "pnp"),
        ("node:22", "4.19.0", "node-modules"),
        ("node:22", "4.19.0", "pnp"),
    ],
    indirect=["box"],
)
def test_it_installs_and_runs_later_commands_without_a_network(
    box: DockerSandbox,  # noqa: F811
    client: docker.DockerClient,  # noqa: F811
    refs: dict[str, str],  # noqa: F811
    workspace: Path,  # noqa: F811
    run: Runner,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    version: str,
    linker: str,
) -> None:
    pack = PACK.replace("MAJOR", version[0])
    hash_it = (
        f"{pack} | node -e \"const h=require('crypto').createHash('sha512');"
        "process.stdin.on('data',d=>h.update(d)).on('end',()=>console.log(h.digest('base64')))\""
    )
    made = client.containers.run(
        refs["node:22"], ["sh", "-c", hash_it], remove=True, network_disabled=True
    )
    pin = f"sha512-{made.decode().strip()}"
    monkeypatch.setattr(fetch_yarn, "_GET", GET.replace("PACK", json.dumps(pack)))
    monkeypatch.setattr(fetch_yarn, "_PINNED", {**fetch_yarn._PINNED, version: pin})
    monkeypatch.setattr(fetch_yarn, "_FETCH", STAND_IN)
    monkeypatch.setattr(fetch_yarn, "_YARN", with_stub())
    manifest = {
        **json.loads(COMMON["package.json"]),
        "packageManager": f"yarn@{version}+sha224.abc",
        "scripts": {"test": "yarn nested", "nested": "yarn --version"},
    }
    files = {
        **COMMON,
        "package.json": json.dumps(manifest).encode(),
        ".yarnrc.yml": json.dumps({"nodeLinker": linker, "enableScripts": True}).encode(),
    }
    got = installed(box, workspace, files, run, update_lock=True)
    assert got.exit_code == 0, got.stdout_tail + got.stderr_tail
    assert got.notes == ()
    assert in_cache(box) == ""
    lock = (workspace / "yarn.lock").read_bytes()
    got = installed(box, workspace, {**files, "yarn.lock": lock}, run)
    assert got.exit_code == 0, got.stdout_tail + got.stderr_tail
    assert said(box, run, "yarn", "--version").strip() == version
    assert said(box, run, "sh", "-c", "cd packages/a && yarn --version").strip() == version
    assert said(box, run, "yarn", "test").strip().splitlines()[-1] == version
    code = "console.log(require('dep'), require('local'))"
    assert said(box, run, "yarn", "node", "-e", code).split() == ["2", "local"]

    monkeypatch.setattr(
        fetch_yarn, "_PINNED", {**fetch_yarn._PINNED, version: f"sha512-{'A' * 86}=="}
    )
    got = installed(box, workspace, {**files, "yarn.lock": lock}, run)
    assert got.exit_code != 0
    assert "it is not the one we know the hash of" in got.stderr_tail


BERRY = b"__metadata:\n  version: 8\n"
PROJECTS: dict[str, dict[str, bytes]] = {
    "named": {"package.json": package("x", packageManager="yarn@4.5.0+sha512.a")},
    "a release candidate": {"package.json": package("x", packageManager="yarn@4.0.0-rc.48")},
    "only a major version": {"package.json": package("x", packageManager="yarn@4")},
    "its own": {
        "package.json": package("x", packageManager="yarn@4.5.0"),
        ".yarnrc.yml": b"nodeLinker: pnp\nyarnPath: ./y.cjs\n",
    },
    "its own, as JSON": {".yarnrc.yml": b'{"nodeLinker": "pnp", "yarnPath": "./y.cjs"}'},
    "its own, in a comment": {".yarnrc.yml": b"# yarnPath: ./y.cjs\n"},
    "a path further in": {
        "package.json": package("x", packageManager="yarn@4.5.0"),
        ".yarnrc.yml": b"initFields:\n  yarnPath: ./y.cjs\n",
    },
    "a path further in, as JSON": {
        "package.json": package("x", packageManager="yarn@4.5.0"),
        ".yarnrc.yml": b'{"initFields": {"yarnPath": "./y.cjs"}}',
    },
    "its own, in braces": {".yarnrc.yml": b'{a: "x#y", yarnPath: ./y.cjs}'},
    "a line break": {
        "package.json": package("x", packageManager="yarn@4.5.0\n"),
        "yarn.lock": BERRY,
    },
    "settings only": {".yarnrc.yml": b""},
    "lockfile only": {"yarn.lock": BERRY},
    "a range": {"package.json": package("x", packageManager="yarn@^4.1.0"), "yarn.lock": BERRY},
    "a path": {"package.json": package("x", packageManager="yarn@4/../../x"), "yarn.lock": BERRY},
    "another manager": {
        "package.json": package("x", packageManager="pnpm@9.0.0"),
        "yarn.lock": BERRY,
    },
}


@pytest.mark.parametrize("name", PROJECTS)
def test_the_image_starts_the_yarn_the_fetch_got(
    client: docker.DockerClient,  # noqa: F811
    refs: dict[str, str],  # noqa: F811
    tmp_path: Path,
    name: str,
) -> None:
    """Both decide by themselves which one it is."""
    files = {"package.json": package("x"), **PROJECTS[name]}
    tree = BlobTree("0" * 40, blobs(files))
    asked = _asked(tree, _read_settings(tree))
    releases = tmp_path / "cache" / "yarn-berry" / "mpilot-releases"
    releases.mkdir(parents=True)
    names = ("4.5.0", "4.0.0-rc.48", "4", "default")
    for release in names:
        (releases / f"{release}.js").write_text(f"console.log('{release}', process.argv.slice(2))")
    for path, data in files.items():
        (tmp_path / "project" / "sub").mkdir(parents=True, exist_ok=True)
        (tmp_path / "project" / path).write_bytes(data)
    (tmp_path / "project" / "y.cjs").write_text("console.log('its own', process.argv.slice(2))")
    for folder in ("/workspace", "/workspace/sub"):
        out = client.containers.run(
            refs["node:22"],
            ["yarn", "run", "x"],
            working_dir=folder,
            remove=True,
            network_disabled=True,
            volumes={
                str(tmp_path / "cache"): {"bind": "/cache", "mode": "ro"},
                str(tmp_path / "project"): {"bind": "/workspace", "mode": "ro"},
            },
        ).decode()
        assert out.strip() == f"{asked or 'its own'} [ 'run', 'x' ]"


@pytest.mark.parametrize(
    ("field", "said"), [("yarn@4.1.0", "yarn 4.1.0"), ("", "the yarn of this project")]
)
def test_yarn_1_never_takes_the_place_of_one_that_is_missing(
    client: docker.DockerClient,  # noqa: F811
    refs: dict[str, str],  # noqa: F811
    field: str,
    said: str,
) -> None:
    project = (
        "cd /tmp && printf '__metadata:\\n' > yarn.lock && "
        f"echo '{json.dumps({'packageManager': field})}' > package.json && yarn install 2>&1"
    )
    command = ["sh", "-c", f"({project}); echo $?; cat /tmp/yarn.lock"]
    out = client.containers.run(refs["node:22"], command, remove=True, network_disabled=True)
    message = f"[mpilot] {said} was not fetched, and there is no network"
    assert out.decode().splitlines() == [message, "1", "__metadata:"]


@pytest.mark.parametrize(
    ("listed", "why"),
    [
        ({"status": 404, "sha256": "a"}, "answered 404"),
        ({"error": "nothing came"}, "nothing came"),
    ],
)
def test_a_yarn_that_cannot_be_downloaded_is_named(
    client: docker.DockerClient,  # noqa: F811
    refs: dict[str, str],  # noqa: F811
    listed: dict[str, Any],
    why: str,
) -> None:
    place = "/tmp/f"  # noqa: S108
    take = {"url": "https://x/y.tgz", "folder": place, "list": f"{place}/l", "name": "4.5.0"}
    script = (
        'mkdir /tmp/f; printf %s "$1" > /tmp/f/l; node -e "$2" -- "$3" 2>&1; echo $?; ls /tmp/f'
    )
    texts = (json.dumps({take["url"]: listed}), fetch_yarn._TAKE_OUT, json.dumps(take))
    out = client.containers.run(
        refs["node:22"], ["sh", "-c", script, "sh", *texts], remove=True, network_disabled=True
    )
    first, code, *left = out.decode().splitlines()
    assert first == f"[mpilot] yarn cannot be had from https://x/y.tgz: {why}"
    assert (code, left) == ("1", ["l"])


def test_yarn_1_is_still_yarn_1(
    client: docker.DockerClient,  # noqa: F811
    refs: dict[str, str],  # noqa: F811
) -> None:
    project = (
        'cd /tmp && echo \'{"name":"x","packageManager":"yarn@1.22.19","scripts":'
        '{"v":"yarn --version"}}\' > package.json && yarn --silent v && yarnpkg --version'
    )
    out = client.containers.run(
        refs["node:22"], ["sh", "-c", project], remove=True, network_disabled=True
    )
    assert out.decode().split() == ["1.22.22", "1.22.22"]


@pytest.mark.network
@pytest.mark.parametrize("version", ["2.4.1", "3.1.1", "3.2.4", "4.0.2", "4.12.0"])
def test_real_releases(
    client: docker.DockerClient,  # noqa: F811
    refs: dict[str, str],  # noqa: F811
    tmp_path: Path,
    run_id: RunId,  # noqa: F811
    workspace: Path,  # noqa: F811
    run: Runner,  # noqa: F811
    version: str,
) -> None:
    """The first lockfile, a frozen install, and a bump, each with the release asked for."""
    driver = driver_for(client, refs, tmp_path, resolve=system_resolve)
    key = cache_key("node", {"yarn.lock": b"real"})
    image = refs["node:18"]
    sandbox = run(driver.create(make_spec(run_id, image, workspace, cache_key=key)))
    assert isinstance(sandbox, DockerSandbox)
    try:

        def go(react: str, lock: bytes, **kw: Any) -> bytes:
            wanted = {"react": react, "resolve": "1.22.0"}
            files = {
                "package.json": package(
                    "repo",
                    packageManager=f"yarn@{version}",
                    scripts={"test": "yarn --version"},
                    dependencies=wanted,
                ),
                ".yarnrc.yml": b"nodeLinker: node-modules\n",
                "yarn.lock": lock,
            }
            got = installed(sandbox, workspace, files, run, **kw)
            assert got.exit_code == 0, got.stdout_tail + got.stderr_tail
            assert said(sandbox, run, "yarn", "test").strip() == version
            code = "console.log(require('react/package.json').version)"
            assert said(sandbox, run, "yarn", "node", "-e", code).strip() == react
            return (workspace / "yarn.lock").read_bytes()

        first = go("17.0.2", b"", update_lock=True)
        assert go("17.0.2", first) == first
        bumped = go("18.2.0", first, update_lock=True)
        meta = re.compile(rb"__metadata:\n(?: +.*\n)+")
        assert meta.findall(bumped) == meta.findall(first)
        assert (workspace / ".yarnrc.yml").read_bytes() == b"nodeLinker: node-modules\n"
    finally:
        run(sandbox.destroy())
