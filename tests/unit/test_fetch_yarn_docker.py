"""P2-22g (SPEC §9.3): installs with yarn 2 to 4, like those in `test_fetch_docker.py`. The
repository brings its own yarn and a plugin; both say when they run."""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import docker
import pytest
from docker_helpers import NONE, Runner, client, run, run_id  # noqa: F401
from test_fetch_docker import (  # noqa: F401
    REGISTRY,
    blobs,
    box,
    in_cache,
    package,
    ran,
    served,
    workspace,
)
from test_fetch_pnpm_yarn_docker import LOAD, PATCH
from test_install_docker import refs  # noqa: F401

from mpilot.detect.env import detect_env
from mpilot.sandbox.driver import DockerSandbox
from mpilot.sandbox.workspace import HostWorkspace
from mpilot.testing.infra_doubles import BlobTree
from mpilot.verify import fetch_yarn
from mpilot.verify.fetch_node import _GUARD, _NODE, _START, NPM_HOSTS
from mpilot.verify.fetch_yarn import _ANSWERS, _ENV
from mpilot.verify.install import install

pytestmark = pytest.mark.docker


def script(who: str) -> str:
    """Yarn's own shell gives up at a file it cannot write."""
    return f"sh -c '{ran(who)}'"


TOOL = package(
    "tool", bin={"tool": "cli.js"}, scripts={"postinstall": f"{script('tool')} && touch made"}
)
PACKAGES = {
    "tool": {"package.json": TOOL, "cli.js": b"#!/bin/sh\n"},
    "dep": {"package.json": package("dep"), "index.js": b"module.exports = 1\n"},
    "other": {"package.json": package("other"), "index.js": b"module.exports = 'other'\n"},
}
ANSWERS, _ = served(PACKAGES, "https://registry.yarnpkg.com")
#: What yarn asks the real registry for goes to `REGISTRY`.
STUB = """
require('node:https').request = (url, options) =>
  require('node:http').request('http://127.0.0.1:4873' + new URL(url).pathname);
"""
STAND_IN = ("/usr/local/bin/node", "-e", REGISTRY, "--", ANSWERS, "/usr/bin/env")
PLUGIN = LOAD % "plugin" + "\nmodule.exports = {name: 'x', factory: () => ({default: {}})}\n"


def with_stub(*, slow: bool = False) -> tuple[str, ...]:
    """The real command. A real fetch takes longer than one here, and what comes too late for
    yarn (`_END` is not for it) must be seen: yarn 4 has an exit code until it is done."""
    [*node, code, end] = fetch_yarn._YARN
    assert code.endswith(_START)
    wait = "const until = Date.now() + 6000; while (Date.now() < until);\n" if slow else ""
    return (*node, STUB + code.removesuffix(_START) + wait + _START, end)


def manifest(**dependencies: str) -> bytes:
    wanted = {
        "tool": "^1.0.0",
        "dep": "patch:dep@npm:1.0.0#./patches/dep.patch",
        "local": "file:./local",
        "linked": "link:./linked",
        **dependencies,
    }
    scripts = {"test": "true", "postinstall": script("root")}
    return package(
        "repo", private=True, workspaces=["packages/*"], scripts=scripts, dependencies=wanted
    )


COMMON = {
    "package.json": manifest(),
    "packages/a/package.json": package(
        "a", scripts={"postinstall": script("a")}, dependencies={"tool": "1.0.0"}
    ),
    "local/package.json": package("local", scripts={"postinstall": script("local")}),
    "local/index.js": b"module.exports = 'local'\n",
    "linked/index.js": b"module.exports = 'linked'\n",
    "patches/dep.patch": PATCH,
    "plugin.cjs": PLUGIN.encode(),
    "yarn.lock": b"",
}


def repository(
    client: docker.DockerClient,  # noqa: F811
    image: str,
    version: str,
    linker: str,
) -> dict[str, bytes]:
    """The yarn is that of the image, with a line that says that it ran."""
    program = f"/opt/yarn-berry/{version[0]}.js"
    yarn = client.containers.run(image, ["cat", program], remove=True, network_disabled=True)
    first, _, rest = yarn.partition(b"\n")
    path = f".yarn/releases/yarn-{version}.cjs"
    settings = {
        "yarnPath": path,
        "plugins": [{"path": "./plugin.cjs", "spec": "x"}],
        "nodeLinker": linker,
        "enableScripts": True,
    }
    return {
        **COMMON,
        ".yarnrc.yml": json.dumps(settings).encode(),
        path: first + b"\n" + (LOAD % "yarnPath").encode() + b";\n" + rest,
    }


def said(box: DockerSandbox, run: Runner, *cmd: str) -> str:  # noqa: F811
    got = run(box.exec(cmd, network=NONE, timeout_s=60))
    assert got.exit_code == 0, got.stdout_tail + got.stderr_tail
    return str(got.stdout_tail)


@pytest.mark.parametrize(
    ("box", "version", "linker"),
    [
        ("node:18", "2.4.2", "node-modules"),
        ("node:22", "3.8.7", "node-modules"),
        ("node:18", "3.8.7", "pnp"),
        ("node:22", "4.19.0", "node-modules"),
        ("node:22", "4.19.0", "pnp"),
    ],
    indirect=["box"],
)
def test_first_lockfile_then_immutable_then_a_bump(
    box: DockerSandbox,  # noqa: F811
    client: docker.DockerClient,  # noqa: F811
    refs: dict[str, str],  # noqa: F811
    workspace: Path,  # noqa: F811
    run: Runner,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    version: str,
    linker: str,
) -> None:
    monkeypatch.setattr(fetch_yarn, "_FETCH", STAND_IN)
    monkeypatch.setattr(fetch_yarn, "_YARN", with_stub())

    def go(files: Mapping[str, bytes], **kwargs: Any) -> bytes:
        tree = BlobTree("0" * 40, blobs(files))
        HostWorkspace(workspace).replace_tree(tree.files)
        env = detect_env(tree, image_ref=lambda tag: f"{tag}@sha256:{'0' * 64}")
        host = HostWorkspace(workspace, sandbox=box)
        got = run(install(box, host, env, tree, **kwargs))
        assert got.exit_code == 0, got.stdout_tail + got.stderr_tail
        assert in_cache(box) == ""
        code = "console.log(require('dep'), require('local'), require('linked'))"
        assert said(box, run, "yarn", "node", "-e", code).split() == ["2", "local", "linked"]
        return (workspace / "yarn.lock").read_bytes()

    files = repository(client, refs["node:22"], version, linker)
    first = go(files, update_lock=True)
    kept = [str(p.relative_to(workspace)) for p in workspace.rglob("*.zip")]
    assert kept, "yarn has a cache on the disk"
    assert all(p.startswith((".yarn/cache/", ".mpilot-yarn/node_modules/")) for p in kept), kept
    assert b'"tool@npm:1.0.0"' in first
    who = {*said(box, run, "cat", "/tmp/ran").split()}  # noqa: S108
    assert {"yarnPath", "plugin", "tool", "local", "root", "a"} <= who
    assert (workspace / "node_modules" / "tool" / "made").exists() == (linker != "pnp")
    assert said(box, run, "sh", "-c", "ls -A /tmp | grep '^tmp' | wc -l").strip() == "0"

    assert go({**files, "yarn.lock": first}) == first

    bumped = go(
        {**files, "package.json": manifest(other="1.0.0"), "yarn.lock": first}, update_lock=True
    )
    assert b'"other@npm:1.0.0"' in bumped
    code = "console.log(require('other'))"
    assert said(box, run, "yarn", "node", "-e", code).strip() == "other"


@pytest.mark.parametrize("version", ["2.4.2", "3.8.7", "4.19.0"])
def test_the_guard_holds_against_the_repositorys_own_settings(
    box: DockerSandbox,  # noqa: F811
    client: docker.DockerClient,  # noqa: F811
    refs: dict[str, str],  # noqa: F811
    run: Runner,  # noqa: F811
    version: str,
) -> None:
    """The clean copy has no such files; here it has, to try the guard by itself."""
    files = repository(client, refs["node:22"], version, "node-modules")
    program = f"/opt/yarn-berry/{version[0]}.js"
    env = (
        *_ENV,
        "YARN_ENABLE_SCRIPTS=true",
        "MPILOT_ANSWERS=x",
        *(["YARN_TASK_POOL_MODE=async"] if version > "4" else []),
    )

    def fetch(copy: Mapping[str, bytes], before: str) -> Any:
        yarn = (*_NODE, STUB + before + _START, "--", program, "install")
        got = run(
            box.fetch((*STAND_IN, *env, *yarn), files=blobs(copy), hosts=NPM_HOSTS, timeout_s=100)
        ).result
        assert not got.timed_out, got
        return got

    assert fetch(files, _GUARD + _ANSWERS).exit_code != 0  # the plugin
    no_plugin = {**json.loads(files[".yarnrc.yml"]), "plugins": []}
    copy = {**files, ".yarnrc.yml": json.dumps(no_plugin).encode()}
    fetch(copy, _GUARD + _ANSWERS)  # scripts are not even turned off
    assert in_cache(box) == ""
    fetch(files, "")  # the control
    assert {"yarnPath", "plugin"} <= {*in_cache(box).split()}
    fetch(copy, "process.env.YARN_IGNORE_PATH = '1';" + _ANSWERS)
    assert {"tool", "root"} <= {*in_cache(box).split()}


def test_a_package_that_a_program_makes_is_not_made_in_the_fetch(
    box: DockerSandbox,  # noqa: F811
    run: Runner,  # noqa: F811
) -> None:
    """`exec:`, which yarn 4 can do without a plugin."""
    copy = blobs(
        {
            "package.json": package("repo", dependencies={"made": "exec:./make.js"}),
            "make.js": (LOAD % "exec").encode(),
            "yarn.lock": b"",
        }
    )
    env = (*_ENV, "YARN_ENABLE_SCRIPTS=true", "MPILOT_ANSWERS=x", "YARN_TASK_POOL_MODE=async")
    program = ("--", "/opt/yarn-berry/4.js", "install", "--mode=skip-build")

    def fetch(before: str) -> None:
        argv = ("/usr/bin/env", *env, *_NODE, before + _START, *program)
        got = run(box.fetch(argv, files=copy, hosts=NPM_HOSTS, timeout_s=60)).result
        assert not got.timed_out, got

    fetch(_GUARD + _ANSWERS)
    assert in_cache(box) == ""
    fetch(_ANSWERS)  # the control
    assert "exec" in in_cache(box).split()


def test_what_was_not_fetched_is_named(
    box: DockerSandbox,  # noqa: F811
    client: docker.DockerClient,  # noqa: F811
    refs: dict[str, str],  # noqa: F811
    workspace: Path,  # noqa: F811
    run: Runner,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(fetch_yarn, "_FETCH", STAND_IN)
    monkeypatch.setattr(fetch_yarn, "_YARN", with_stub(slow=True))
    files = repository(client, refs["node:22"], "4.19.0", "node-modules")
    tree = BlobTree("0" * 40, blobs(files))
    more = {**files, "package.json": manifest(other="1.0.0")}  # not what the fetch is told
    HostWorkspace(workspace).replace_tree(blobs(more))
    env = detect_env(tree, image_ref=lambda tag: f"{tag}@sha256:{'0' * 64}")
    host = HostWorkspace(workspace, sandbox=box)
    got = run(install(box, host, env, tree, update_lock=True))
    assert got.exit_code != 0
    said = got.stdout_tail + got.stderr_tail
    assert (
        "[mpilot] not fetched, and there is no network: https://registry.yarnpkg.com/other" in said
    )


#: `yarn_answers.js` with a registry in place of the real one, in two processes: one keeps, one
#: gives. "/ill" is a server's error; the others are named after what goes wrong.
ASK = """
const http = require('node:http');
const https = require('node:https');
let asked = [];
const registry = http.createServer((req, res) => {
  asked.push(req.url);
  if (req.url === '/ill') { res.writeHead(503); return res.end('ill'); }
  if (req.url === '/moved') {
    res.writeHead(302, {location: '/x', 'set-cookie': 'a'});
    return res.end();
  }
  if (req.url === '/slow') {
    for (const n of [1, 2, 3, 4, 5]) setTimeout(() => res.write(`${n}`), n * 300);
    return setTimeout(() => res.end(), 1800);
  }
  if (req.url === '/stalled') { res.writeHead(200); return res.write('half'); }
  if (req.url === '/silent') return null;
  if (req.url === '/broken') { res.writeHead(200, {'content-length': 9}); res.write('half');
    return setTimeout(() => res.destroy(), 50); }
  res.writeHead(200, {'content-type': 'text/x'});
  return res.end('it is ' + req.url + req.headers.accept);
}).listen(4999, '127.0.0.1');
registry.unref();
https.request = (url, options, callback) => {
  const to = 'http://127.0.0.1:4999' + new URL(url).pathname;
  return http.request(to, {method: options.method, headers: options.headers}, callback);
};
ANSWERS
const ask = (path, accept, method = 'GET', host = 'registry.npmjs.org') => new Promise((done) => {
  const options = {method, headers: {accept}};
  const req = https.request(`https://${host}/${path}`, options);
  options.headers = null;  // as yarn does
  req.on('error', (error) => done(String(error.message)));
  req.on('response', async (res) => {
    let text = '';
    try { for await (const part of res) text += part; } catch { return done('broken'); }
    done([res.statusCode, text, res.headers.location ?? null, res.headers['set-cookie'] ?? null]);
  });
  req.end();
});
(async () => {
  const out = {};
  const questions = Object.entries(JSON.parse(process.argv[1]));
  for (const [name, args] of questions) out[name] = await ask(...args);
  console.log(JSON.stringify({out, asked}));
})();
""".replace("ANSWERS", _ANSWERS.replace("IDLE_MS = 60000", "IDLE_MS = 700"))


def test_answers_are_kept_and_given_again(box: DockerSandbox, run: Runner) -> None:  # noqa: F811
    def ask(keep: bool, answers: str, **questions: list[str]) -> tuple[dict[str, Any], list[str]]:
        env = (
            "env",
            "MPILOT_CACHE=/tmp/c",
            f"MPILOT_ANSWERS={answers}",
            f"MPILOT_KEEP={int(keep)}",
        )
        out = json.loads(said(box, run, *env, "node", "-e", ASK, json.dumps(questions)))
        return out["out"], out["asked"]

    questions = {
        "a": ["x", "one"],
        "b": ["x", "two"],
        "moved": ["moved", "one"],
        "tgz": ["x/-/x.tgz", "one"],
        "large": ["y", "z" * 7000],
    }
    first, asked = ask(True, "1", **questions, ill=["ill", "one"], broken=["broken", "one"])
    assert first["a"] == [200, "it is /xone", None, None]
    assert first["b"] == [200, "it is /xtwo", None, None]
    assert first["moved"] == [302, "", "/x", None]
    assert first["ill"][0] == 503
    assert isinstance(first["broken"], str)
    assert len(asked) == 7

    # The time counts from the last piece, and nothing is left waiting: this comes to an end.
    late, _ = ask(True, "4", slow=["slow", "a"], stalled=["stalled", "a"], silent=["silent", "a"])
    assert late["slow"][:2] == [200, "12345"]
    assert isinstance(late["stalled"], str)
    assert isinstance(late["silent"], str)

    again, asked = ask(False, "1", **questions)
    assert again == {name: first[name] for name in questions}
    assert asked == []
    other = {"post": ["x", "one", "POST"], "elsewhere": ["x", "one", "GET", "example.com"]}
    missing, asked = ask(
        False, "1", c=["x", "three"], ill=["ill", "one"], broken=["broken", "one"], **other
    )
    nothing = "[mpilot] not fetched, and there is no network: https://registry.npmjs.org/"
    assert [missing[name] for name in ("c", "ill", "broken")] == [
        *(nothing + "x", nothing + "ill", nothing + "broken"),
    ]
    assert asked == ["/x", "/x"]  # not ours to answer: they go where they would
    assert ask(False, "2", a=questions["a"])[0]["a"] == nothing + "x"  # another run's fetch

    _, asked = ask(True, "2", **questions)
    assert "/x/-/x.tgz" not in asked  # a package never changes
    assert len(asked) == 4
    left = "ls /tmp/c/mpilot-answers | grep -c new-; ls -d /tmp/mpilot-*; true"
    assert said(box, run, "sh", "-c", left).strip() == "0"

    change = (
        "cd /tmp/c/mpilot-answers; for f in $(ls | grep -E '^[0-9a-f]{64}$'); do echo x >> $f; done"
    )
    said(box, run, "sh", "-c", change)
    assert isinstance(ask(False, "1", a=questions["a"])[0]["a"], str)  # not what it was
    _, asked = ask(True, "3", tgz=questions["tgz"])
    assert asked == ["/x/-/x.tgz"]
