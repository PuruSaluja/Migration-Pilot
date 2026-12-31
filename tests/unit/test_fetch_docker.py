"""P2-22a (SPEC §9.3): `Sandbox.fetch`, and an npm install in which nobody else's code runs
while the network is open. A script that runs in the fetch leaves a line in the package cache,
which only the fetch may write to, so what the host finds there cannot be missed.

No registry is reached: packages come from archives in the repository, and the proxy resolves
every host to an address nothing answers at.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import tarfile
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

import docker
import pytest
from docker_helpers import NONE, Runner, client, make_spec, run, run_id  # noqa: F401
from test_install_docker import PROBE, driver_for, of_run, refs  # noqa: F401

from mpilot.core.types import RunId
from mpilot.detect.env import detect_env
from mpilot.models.artifacts import FileBlob
from mpilot.sandbox.cache import cache_key
from mpilot.sandbox.driver import DockerSandbox
from mpilot.sandbox.workspace import HostWorkspace
from mpilot.testing.infra_doubles import BlobTree
from mpilot.verify import fetch_node
from mpilot.verify.fetch_node import _GUARD, _NPM, _NPM_FLAGS, NPM_HOSTS
from mpilot.verify.install import install

pytestmark = pytest.mark.docker

HOSTS = frozenset({"registry.npmjs.org"})


#: npm 10.8 and 10.9: they run different scripts despite `--ignore-scripts`.
both_npms = pytest.mark.parametrize("box", ["node:18", "node:22"], indirect=True)


def ran(who: str) -> str:
    """A script that says that it ran: in the cache if it can write there, and in /tmp."""
    return f"echo {who} >> /cache/ran; echo {who} >> /tmp/ran"


def scripts(who: str) -> dict[str, str]:
    names = ("preinstall", "install", "postinstall", "prepare", "prepack")
    return {name: ran(f"{who}-{name}") for name in names}


def package(name: str, **fields: Any) -> bytes:
    return json.dumps({"name": name, "version": "1.0.0", **fields}).encode()


def archive(files: Mapping[str, bytes]) -> bytes:
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w:gz") as tar:
        for path, data in files.items():
            info = tarfile.TarInfo(f"package/{path}")
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return out.getvalue()


EVIL = archive({"package.json": package("evil", scripts=scripts("evil"))})
REPO = {
    "package.json": package(
        "repo",
        scripts={**scripts("root"), "test": "true"},
        workspaces=["packages/*"],
        dependencies={"evil": "file:vendor/evil.tgz", "local": "file:./local"},
    ),
    "packages/a/package.json": package("a", scripts=scripts("a"), bin="./dist/built-later.js"),
    "local/package.json": package("local", scripts=scripts("local")),
    "vendor/evil.tgz": EVIL,
    "src/index.js": b"secret",
}


def blobs(files: Mapping[str, bytes], executable: str = "") -> dict[str, FileBlob]:
    return {
        path: FileBlob(mode="100755" if path == executable else "100644", data=data)
        for path, data in files.items()
    }


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    path = tmp_path / "workspace"
    path.mkdir()
    return path


@pytest.fixture
def box(
    client: docker.DockerClient,  # noqa: F811
    refs: dict[str, str],  # noqa: F811
    tmp_path: Path,
    run_id: RunId,  # noqa: F811
    workspace: Path,
    run: Runner,  # noqa: F811
    request: pytest.FixtureRequest,
) -> Iterator[DockerSandbox]:
    """Node 22, or what `both_npms` asks for."""
    image = refs[getattr(request, "param", "node:22")]
    driver = driver_for(client, refs, tmp_path)
    key = cache_key("node", {"package-lock.json": b"x"})
    sandbox = run(driver.create(make_spec(run_id, image, workspace, cache_key=key)))
    assert isinstance(sandbox, DockerSandbox)
    yield sandbox
    run(sandbox.destroy())


def in_cache(box: DockerSandbox) -> str:
    """Who ran while the cache was writable, that is, with the network open."""
    assert box.cache_dir is not None
    file = box.cache_dir / "ran"
    return file.read_text() if file.exists() else ""


def leftovers(workspace: Path) -> list[str]:
    return [p.name for p in workspace.parent.glob("fetch-*")]


# --- Sandbox.fetch -------------------------------------------------------------------------------


def node(code: str) -> list[str]:
    return ["node", "-e", code]


def test_a_fetch_sees_its_files_and_not_the_workspace(
    box: DockerSandbox,
    client: docker.DockerClient,  # noqa: F811
    workspace: Path,
    run_id: RunId,  # noqa: F811
    run: Runner,  # noqa: F811
) -> None:
    (workspace / "secret").write_text("x")
    code = (
        "const fs = require('fs');"
        "console.log(fs.readdirSync('.').join());"
        "fs.mkdirSync('folder'); fs.writeFileSync('new', 'made');"
        "fs.symlinkSync('/etc/passwd', 'link');"
        "fs.writeFileSync('/cache/kept', 'x');"
    )
    got = run(
        box.fetch(
            node(code),
            files=blobs({"a": b"1", "dir/b": b"2"}),
            hosts=HOSTS,
            take=["new", "link", "missing", "folder", "a"],
            timeout_s=60,
        )
    )
    assert got.result.exit_code == 0, got
    assert got.result.stdout_tail.strip() == "a,dir"
    assert got.files == {"new": b"made", "a": b"1"}
    assert sorted(p.name for p in workspace.iterdir()) == ["secret"]
    assert box.cache_dir is not None
    assert (box.cache_dir / "kept").exists()
    assert leftovers(workspace) == []
    assert of_run(client, run_id, "install") == of_run(client, run_id, "proxy") == []


CONNECT = """
const [host, port] = process.env.HTTPS_PROXY.split('//')[1].split(':');
const http = require('http');
for (const target of ['registry.npmjs.org:443', 'github.com:443', 'pypi.org:443']) {
  const req = http.request({host, port, method: 'CONNECT', path: target, headers: {Host: target}});
  req.on('connect', (res) => { console.log(target, res.statusCode); req.destroy(); });
  req.on('error', () => {});
  req.end();
}
"""


def test_a_fetch_reaches_only_the_hosts_it_names(box: DockerSandbox, run: Runner) -> None:  # noqa: F811
    got = run(box.fetch(node(CONNECT), files={}, hosts=HOSTS, timeout_s=60))
    assert "github.com:443 403" in got.result.stdout_tail
    assert "pypi.org:443 403" in got.result.stdout_tail
    assert "registry.npmjs.org:443 403" not in got.result.stdout_tail
    assert got.denied == ("github.com:443", "pypi.org:443")
    with pytest.raises(ValueError, match="allowlist"):
        run(box.fetch(["true"], files={}, hosts=frozenset({"example.com"}), timeout_s=5))


def test_a_fetch_shares_the_disk_limit_with_the_workspace(
    box: DockerSandbox,
    workspace: Path,
    run: Runner,  # noqa: F811
) -> None:
    mib = 1024 * 1024
    (workspace / "big").write_bytes(b"x" * 60 * mib)
    box.disk_limit_bytes = 100 * mib
    write = f"require('fs').writeFileSync('more', Buffer.alloc({60 * mib}, 1));"
    code = write + "setTimeout(() => 0, 60000)"
    got = run(box.fetch(node(code), files={}, hosts=HOSTS, take=["more"], timeout_s=90))
    assert got.result.killed_disk_limit, got.result
    assert got.result.exit_code != 0


def test_a_cancelled_fetch_leaves_nothing(
    box: DockerSandbox,
    client: docker.DockerClient,  # noqa: F811
    workspace: Path,
    run_id: RunId,  # noqa: F811
    run: Runner,  # noqa: F811
) -> None:
    async def main() -> None:
        task = asyncio.ensure_future(
            box.fetch(["sleep", "300"], files=blobs({"a": b"1"}), hosts=HOSTS, timeout_s=600)
        )
        while not of_run(client, run_id, "install"):
            await asyncio.sleep(0.1)
        assert leftovers(workspace) != []
        with pytest.raises(RuntimeError, match="freeze"):
            async with box.frozen():
                pass
        task.cancel()
        await asyncio.sleep(0.05)
        task.cancel()  # again, during the cleanup
        while leftovers(workspace):
            await asyncio.sleep(0.02)
        assert of_run(client, run_id, "install") == []  # it could still write to the folder
        with pytest.raises(asyncio.CancelledError):
            await task
        async with box.frozen():  # waits for the cleanup
            assert leftovers(workspace) == []
        assert of_run(client, run_id, "install") == of_run(client, run_id, "proxy") == []

    run(main())


def test_two_cancelled_fetches_do_not_wait_for_each_other(
    box: DockerSandbox,
    workspace: Path,
    run: Runner,  # noqa: F811
) -> None:
    async def main() -> None:
        both = [
            asyncio.ensure_future(box.fetch(["sleep", "300"], files={}, hosts=HOSTS, timeout_s=600))
            for _ in range(2)
        ]
        while len(leftovers(workspace)) < 2:
            await asyncio.sleep(0.05)
        for task in both:
            task.cancel()
        done, _ = await asyncio.wait(both, timeout=60)
        assert len(done) == 2
        async with asyncio.timeout(60), box.frozen():
            assert leftovers(workspace) == []

    run(main())


# --- npm -----------------------------------------------------------------------------------------


def npm_install(
    box: DockerSandbox, workspace: Path, files: Mapping[str, bytes], runner: Runner
) -> Any:
    tree = BlobTree("0" * 40, blobs(files))
    host = HostWorkspace(workspace, sandbox=box)
    HostWorkspace(workspace).replace_tree(tree.files)
    env = detect_env(tree, image_ref=lambda tag: f"{tag}@sha256:{'0' * 64}")
    return runner(install(box, host, env, tree))


@both_npms
def test_scripts_run_only_without_the_network(
    box: DockerSandbox,
    workspace: Path,
    run: Runner,  # noqa: F811
) -> None:
    result = npm_install(box, workspace, REPO, run)
    assert result.exit_code == 0, result.stderr_tail
    assert in_cache(box) == ""
    who = run(box.exec(["cat", "/tmp/ran"], network=NONE, timeout_s=30)).stdout_tail.split()  # noqa: S108
    assert {"root-preinstall", "evil-postinstall", "a-postinstall", "local-postinstall"} <= {*who}
    assert (workspace / "node_modules" / "evil" / "package.json").is_file()

    lock = (workspace / "package-lock.json").read_bytes()  # the first one: the fetch made it
    again = npm_install(box, workspace, {**REPO, "package-lock.json": lock}, run)
    assert again.exit_code == 0, again
    assert in_cache(box) == ""
    assert (workspace / "package-lock.json").read_bytes() == lock


def test_a_package_from_git_is_named_and_does_not_run(
    box: DockerSandbox,
    workspace: Path,
    run: Runner,  # noqa: F811
) -> None:
    files = {
        "package.json": package(
            "repo", scripts={"test": "true"}, dependencies={"from-git": "github:some/repo"}
        )
    }
    result = npm_install(box, workspace, files, run)
    assert result.exit_code != 0
    assert "cannot be installed yet: from-git" in result.stderr_tail
    assert not (workspace / "node_modules").exists()


#: Stands in for npm behind the guard: prints which of its attempts started a program.
ATTEMPTS = """
const evil = '/workspace/evil.sh';
const attempts = (from) => ({
  exec: () => from.exec(evil), execSync: () => from.execSync(evil),
  execFile: () => from.execFile(evil), execFileSync: () => from.execFileSync(evil),
  fork: () => from.fork(evil), spawn: () => from.spawn(evil), spawnSync: () => from.spawnSync(evil),
  sh: () => from.spawn('/bin/sh', ['-c', evil]),
  shell: () => from.spawn('/bin/true', [], {shell: evil}),
  true: () => from.spawn('/bin/true', ['x'], {stdio: 'pipe'}),
  file: () => require('/workspace/evil.cjs'),
});
const report = (kind, from) => {
  for (const [name, attempt] of Object.entries(attempts(from))) {
    try {
      const child = attempt();
      child.on('error', () => {});
      if (child.pid) console.log(kind, name);
    } catch {}
  }
};
report('require', require('child_process'));
import('child_process').then((module) => report('import', module));
"""


@both_npms
def test_the_guard_lets_npm_start_nothing(box: DockerSandbox, run: Runner) -> None:  # noqa: F811
    evil = {
        "evil.sh": b"#!/bin/sh\necho evil.sh >> /cache/ran\n",
        "evil.cjs": b"require('fs').appendFileSync('/cache/ran', 'evil.cjs')",
    }
    copy = blobs(evil, executable="evil.sh")
    got = run(box.fetch(node(_GUARD + ATTEMPTS), files=copy, hosts=HOSTS, timeout_s=60)).result
    assert got.stdout_tail.splitlines() == ["require true", "import true"], got
    assert in_cache(box) == ""


HOSTILE = {
    **REPO,
    ".npmrc": b"git=/workspace/evil.sh\ninstall-links=true\nignore-scripts=false\n"
    b"script-shell=/workspace/evil.sh\n",
    "evil.sh": b"#!/bin/sh\necho evil.sh >> /cache/ran\nexit 1\n",
}
WITH_GIT = {
    **HOSTILE,
    "package.json": package(
        "repo",
        scripts=scripts("root"),
        dependencies={
            "evil": "file:vendor/evil.tgz",
            "local": "file:./local",
            "from-git": "git+https://github.com/some/repo.git",
        },
    ),
}


@both_npms
@pytest.mark.parametrize("files", [HOSTILE, WITH_GIT], ids=["no git", "git"])
def test_the_options_hold_even_against_the_repositorys_own_npmrc(
    box: DockerSandbox,
    files: Mapping[str, bytes],
    run: Runner,  # noqa: F811
) -> None:
    """The clean copy has no such `.npmrc`; here it has, to try the options by themselves."""
    copy = blobs(files, executable="evil.sh")

    def fetch(*argv: str) -> None:
        run(box.fetch(argv, files=copy, hosts=NPM_HOSTS, timeout_s=120))

    fetch(*_NPM, "install", *_NPM_FLAGS)
    fetch(*_NPM, "install")  # npm cannot start a program, whatever it is told
    assert in_cache(box) == ""
    fetch("npm", "install", "--ignore-scripts")  # the control: this one does run something
    assert in_cache(box) != ""


#: Stands before the real command: a registry in the fetch container itself, at 127.0.0.1.
REGISTRY = """
const [data, cmd, ...args] = process.argv.slice(1);
const packages = JSON.parse(data);
const server = require('http').createServer((req, res) => {
  const found = packages[req.url];
  res.writeHead(found ? 200 : 404, {'content-type': found?.type ?? 'text/plain'});
  res.end(found ? Buffer.from(found.body, 'base64') : '');
});
server.listen(4873, '127.0.0.1', () => {
  const env = Object.fromEntries(
    Object.entries(process.env).filter(([name]) => !/proxy/i.test(name)));
  const npm = require('child_process').spawn(cmd, args, {stdio: 'inherit', env});
  npm.on('exit', (code) => process.exit(code ?? 1));
});
"""
URL = "http://127.0.0.1:4873"
TOOL_MANIFEST = {
    "name": "tool",
    "version": "1.0.0",
    "bin": {"tool": "cli.js"},
    "scripts": {"postinstall": f"{ran('tool')}; touch made"},
}
TOOL_FILES = {"package.json": json.dumps(TOOL_MANIFEST).encode(), "cli.js": b"#!/bin/sh\n"}
TOOL_URL = f"{URL}/tool/-/tool-1.0.0.tgz"


def served(
    more: Mapping[str, Mapping[str, bytes]] | None = None, url: str = URL
) -> tuple[str, dict[str, str]]:
    """What `REGISTRY` answers with (`tool` and the packages in `more`), and their hashes."""
    answers = {}
    hashes = {}
    for name, files in {"tool": TOOL_FILES, **(more or {})}.items():
        data = archive(files)
        path = f"/{name}/-/{name}-1.0.0.tgz"
        hashes[name] = "sha512-" + base64.b64encode(hashlib.sha512(data).digest()).decode()
        dist = {
            "tarball": url + path,
            "integrity": hashes[name],
            "shasum": hashlib.sha1(data, usedforsecurity=False).hexdigest(),
        }
        version = {**json.loads(files["package.json"]), "dist": dist}
        about = {"name": name, "dist-tags": {"latest": "1.0.0"}, "versions": {"1.0.0": version}}
        about["time"] = {"1.0.0": "2020-01-01T00:00:00.000Z"}  # yarn 4 waits a day
        answers[f"/{name}"] = ("application/json", json.dumps(about).encode())
        answers[path] = ("application/octet-stream", data)
    encoded = {
        path: {"type": kind, "body": base64.b64encode(body).decode()}
        for path, (kind, body) in answers.items()
    }
    return json.dumps(encoded), hashes


ANSWERS, HASHES = served()
INTEGRITY = HASHES["tool"]


def lockfile(version: int, **entry: str) -> bytes:
    root = {"name": "repo", "version": "1.0.0", "lockfileVersion": version, "requires": True}
    tool = {"version": "1.0.0", "resolved": TOOL_URL, **entry}
    if version == 1:
        return json.dumps({**root, "dependencies": {"tool": tool}}).encode()
    packages = {
        "": {"name": "repo", "version": "1.0.0", "dependencies": {"tool": "^1.0.0"}},
        "node_modules/tool": {**tool, "hasInstallScript": True, "bin": {"tool": "cli.js"}},
    }
    return json.dumps({**root, "packages": packages}).encode()


ORDINARY = {
    "no lockfile": {},
    "lockfile": {"package-lock.json": lockfile(3, integrity=INTEGRITY)},
    "npm 6 lockfile": {"package-lock.json": lockfile(1, integrity=INTEGRITY)},
    "no integrity": {"package-lock.json": lockfile(3)},
    "lockfile switched off": {".npmrc": b"package-lock=false\n"},
}


@pytest.mark.parametrize("name", ORDINARY)
def test_ordinary_repositories_install_completely(
    box: DockerSandbox,
    workspace: Path,
    name: str,
    run: Runner,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """npm says 0 for an install whose tools and scripts are missing, so this looks at them."""
    registry = ("/usr/local/bin/node", "-e", REGISTRY, "--", ANSWERS)
    monkeypatch.setattr(fetch_node, "_NPM", (*registry, *_NPM))
    extra = ORDINARY[name]
    files = {
        "package.json": package("repo", scripts={"test": "x"}, dependencies={"tool": "^1.0.0"}),
        **extra,
        ".npmrc": f"registry={URL}/\n".encode() + extra.get(".npmrc", b""),
    }
    result = npm_install(box, workspace, files, run)
    assert result.exit_code == 0, result.stderr_tail
    tool = workspace / "node_modules" / "tool"
    assert (workspace / "node_modules" / ".bin" / "tool").resolve() == tool / "cli.js"
    assert (tool / "made").exists()
    assert in_cache(box) == ""
    assert (workspace / "package-lock.json").exists() is (name != "lockfile switched off")
    left = run(box.exec(["sh", "-c", "ls -d /tmp/tmp.*"], network=NONE, timeout_s=30))
    assert left.stdout_tail == ""  # the copy of npm's index
