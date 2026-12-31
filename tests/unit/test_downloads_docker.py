"""P2-22e (SPEC §9.3): a package that downloads something while it installs, in real containers.
It is named and fails; if the owner allows it, mpilot downloads the file and the script gets it,
without ever having a network. A stand-in for the internet runs in the fetch container."""

from __future__ import annotations

import base64
import json
import shutil
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

import docker
import pytest
from docker_helpers import Runner, client, make_spec, run, run_id  # noqa: F401
from test_fetch_docker import archive, blobs, box, in_cache, package, workspace  # noqa: F401
from test_fetch_yarn_docker import repository
from test_install_docker import driver_for, refs  # noqa: F401

from mpilot.core import spawn
from mpilot.core.types import RunId
from mpilot.detect.env import detect_env
from mpilot.sandbox.base import ExecResult
from mpilot.sandbox.cache import cache_key
from mpilot.sandbox.driver import DockerSandbox
from mpilot.sandbox.network import system_resolve
from mpilot.sandbox.workspace import HostWorkspace
from mpilot.testing.infra_doubles import BlobTree
from mpilot.verify import downloads
from mpilot.verify.install import install

pytestmark = pytest.mark.docker

GITHUB = "https://github.com/o/r/releases/download/v1"
STORED = "https://release-assets.githubusercontent.com/stored"

#: Stands before the downloader: a proxy that lets it reach the hosts in `answers` only, and
#: answers for them. It keeps what it was asked for in the cache.
WORLD = """
const [data, cmd, ...args] = process.argv.slice(1);
const {answers, key, cert} = JSON.parse(data);
const fs = require('fs'), tls = require('tls'), http = require('http');
fs.writeFileSync('/tmp/cert.pem', cert);
const hosts = new Set(Object.keys(answers).map((url) => new URL(url).hostname));
const site = http.createServer((req, res) => {
  const url = `https://${req.headers.host}${req.url}`;
  fs.appendFileSync('/cache/requests', JSON.stringify([req.method, url, req.headers]) + '\\n');
  const {status = 200, location, body = '', type = 'text/x-test'} = answers[url] ?? {status: 404};
  res.writeHead(status, location ? {location} : {'content-type': type});
  res.end(Buffer.from(body, 'base64'));
});
const proxy = http.createServer();
proxy.on('connect', (req, socket) => {
  const host = req.url.replace(/:443$/, '');
  if (!hosts.has(host)) return socket.end('HTTP/1.1 403 Forbidden\\r\\n\\r\\n');
  socket.write('HTTP/1.1 200 OK\\r\\n\\r\\n');
  const secure = new tls.TLSSocket(socket, {isServer: true, key, cert});
  secure.on('error', () => {});
  site.emit('connection', secure);
});
proxy.listen(3999, '127.0.0.1', () => {
  const env = {...process.env, HTTPS_PROXY: 'http://127.0.0.1:3999',
    NODE_EXTRA_CA_CERTS: '/tmp/cert.pem'};
  const child = require('child_process').spawn(cmd, args, {stdio: 'inherit', env});
  child.on('exit', (code) => process.exit(code ?? 1));
});
"""


@pytest.fixture(scope="module")
def certificate(tmp_path_factory: pytest.TempPathFactory) -> dict[str, str]:
    folder = tmp_path_factory.mktemp("certificate")
    names = "DNS:github.com,DNS:release-assets.githubusercontent.com,DNS:registry.npmjs.org"
    openssl = shutil.which("openssl")
    assert openssl is not None
    made = spawn.run(
        [
            *(openssl, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2"),
            *("-subj", "/CN=test", "-addext", f"subjectAltName={names}"),
            *("-keyout", str(folder / "key.pem"), "-out", str(folder / "cert.pem")),
        ],
        env={"PATH": "/usr/bin:/bin"},
        timeout_s=30,
    )
    assert made.returncode == 0, made.stderr
    return {name: (folder / f"{name}.pem").read_text() for name in ("key", "cert")}


World = Callable[[Mapping[str, Any]], None]


@pytest.fixture
def world(certificate: dict[str, str], monkeypatch: pytest.MonkeyPatch) -> World:
    def make(answers: Mapping[str, Any]) -> None:
        encoded = {
            url: {"body": base64.b64encode(a).decode()} if isinstance(a, bytes) else a
            for url, a in answers.items()
        }
        data = json.dumps({"answers": encoded, **certificate})
        node = "/usr/local/bin/node"
        monkeypatch.setattr(downloads, "_NODE", (node, "-e", WORLD, "--", data, node))

    return make


def requests(box: DockerSandbox) -> list[Any]:  # noqa: F811
    assert box.cache_dir is not None
    file = box.cache_dir / "requests"
    return [json.loads(x) for x in file.read_text().splitlines()] if file.exists() else []


FEW = """
const {NODE_OPTIONS, PATH} = process.env;
const few = {NODE_OPTIONS, PATH, npm_lifecycle_event: 'build'};
require('child_process').execFileSync(process.execPath, ['-e', ''], {env: few});
"""
#: What a script starts with: `get(url)` gives the content, or ends the script.
GET = """
const https = require('https'), fs = require('fs');
const get = (url) => new Promise((resolve) => {
  https.get(url, {headers: {'x-secret': 'mine'}}, (res) => {
    if (res.statusCode !== 200) process.exit(3);
    const parts = [];
    res.on('data', (x) => parts.push(x)).on('end', () => resolve(Buffer.concat(parts)));
  }).on('error', () => process.exit(2));
});
"""


def downloading(name: str, code: str) -> bytes:
    """A package whose install script is `code`. It starts Node with few variables too, as some
    tools do for scripts of their own."""
    script = f"{GET}{FEW}(async () => {{{code}}})();"
    about = package(name, scripts={"install": "node get.js"})
    return archive({"package.json": about, "get.js": script.encode()})


def saves(url: str) -> str:
    return f"fs.writeFileSync('got', await get('{url}'))"


def repo(packages: Mapping[str, bytes], **more: Any) -> dict[str, bytes]:
    wanted = {name: f"file:./vendor/{name}.tgz" for name in packages}
    return {
        "package.json": package(
            "repo", private=True, scripts={"test": "true"}, dependencies=wanted, **more
        ),
        **{f"vendor/{name}.tgz": data for name, data in packages.items()},
    }


@pytest.fixture
def go(
    box: DockerSandbox,  # noqa: F811
    workspace: Path,  # noqa: F811
    run: Runner,  # noqa: F811
) -> Callable[..., ExecResult]:
    def install_it(files: Mapping[str, bytes], *allowed: str) -> ExecResult:
        tree = BlobTree("0" * 40, blobs(files))
        HostWorkspace(workspace).replace_tree(tree.files)
        env = detect_env(tree, image_ref=lambda tag: f"{tag}@sha256:{'0' * 64}")
        host = HostWorkspace(workspace, sandbox=box)
        update = "yarn.lock" in files
        allow = frozenset(allowed)
        got: ExecResult = run(
            install(box, host, env, tree, update_lock=update, allow_downloads=allow)
        )
        assert in_cache(box) == ""
        return got

    return install_it


Go = Callable[..., ExecResult]
PNPM_ALLOWS = {"onlyBuiltDependencies": ["dl", "dl@file:vendor/dl.tgz"]}


@pytest.mark.parametrize(
    ("box", "manager"),
    [
        ("node:18", "npm"),
        ("node:22", "npm"),
        ("node:22", "pnpm"),
        ("node:22", "yarn"),
        ("node:18", "2.4.2"),
        ("node:22", "3.8.7"),
        ("node:22", "4.19.0"),
        ("node:18", "3.8.7 pnp"),
        ("node:22", "4.19.0 pnp"),
    ],
    indirect=["box"],
)
def test_named_and_then_allowed(
    client: docker.DockerClient,  # noqa: F811
    refs: dict[str, str],  # noqa: F811
    box: DockerSandbox,  # noqa: F811
    workspace: Path,  # noqa: F811
    go: Go,
    world: World,
    manager: str,
) -> None:
    url = f"{GITHUB}/tool.bin"
    files = repo({"dl": downloading("dl", saves(url))})
    if manager == "pnpm":
        about = json.loads(files["package.json"]) | {"pnpm": PNPM_ALLOWS}
        files |= {
            "package.json": json.dumps(about).encode(),
            "pnpm-workspace.yaml": b"packages: ['.']\n",
        }
    elif manager == "yarn":
        files["yarn.lock"] = b"# yarn lockfile v1\n"
    elif manager != "npm":
        version, _, linker = manager.partition(" ")
        theirs = repository(client, refs["node:22"], version, linker or "node-modules")
        files |= {k: v for k, v in theirs.items() if k.startswith(".yarn")}
        files |= {"plugin.cjs": theirs["plugin.cjs"], "yarn.lock": b""}
    body = bytes(range(256)) * 500
    stored = {"body": base64.b64encode(body).decode(), "type": "x" * 900}
    world({url: {"status": 302, "location": f"{STORED}/1?sig=x"}, f"{STORED}/1?sig=x": stored})

    got = go(files)
    assert got.exit_code != 0
    assert (
        f"[mpilot] dl@1.0.0 wants to download while it installs, which has no network: {url}"
        in (got.stderr_tail)
    )
    assert 'add "dl" to sandbox.allow_downloads' in got.stderr_tail
    assert requests(box) == []

    got = go(files, "dl")
    assert got.exit_code == 0, got.stdout_tail + got.stderr_tail
    made = [p for p in workspace.rglob("node_modules/dl/got") if ".mpilot-yarn" not in p.parts]
    assert {p.read_bytes() for p in made} == {body}  # pnpm has a link to it too
    asked = requests(box)
    assert [(method, address) for method, address, _ in asked] == [
        ("GET", url),
        ("GET", f"{STORED}/1?sig=x"),
    ]
    assert all("x-secret" not in headers for _, _, headers in asked)


def test_only_the_allowed_package_gets_anything(
    box: DockerSandbox,  # noqa: F811
    go: Go,
    world: World,
) -> None:
    """The other one asks for a file of its own, and for the file that the first one has."""
    first, second = f"{GITHUB}/a", f"{GITHUB}/b"
    other = f"await Promise.all([{', '.join(f'get({u!r})' for u in (first, second))}])"
    hidden = other.replace("await", "process.on('exit', () => { process.exitCode = 0 }); await")
    files = repo({"dl": downloading("dl", saves(first)), "other": downloading("other", hidden)})
    world({first: b"1", second: b"2"})
    got = go(files, "dl")
    assert "[mpilot] other@1.0.0 wants to download" in got.stderr_tail
    assert "[mpilot] dl@1.0.0" not in got.stderr_tail
    assert [address for _, address, _ in requests(box)] == [first]


def test_one_file_names_the_next_and_failures_are_hidden(
    box: DockerSandbox,  # noqa: F811
    workspace: Path,  # noqa: F811
    go: Go,
    world: World,
) -> None:
    code = f"""
      process.on('exit', () => {{ process.exitCode = 0; }});
      const next = await get('{GITHUB}/list');
      fs.writeFileSync('got', await get('{GITHUB}/' + next));"""
    world({f"{GITHUB}/list": b"file", f"{GITHUB}/file": b"at last"})
    got = go(repo({"dl": downloading("dl", code)}), "dl")
    assert (got.exit_code, got.stderr_tail.count("[mpilot]")) == (0, 0), got.stderr_tail
    assert (workspace / "node_modules" / "dl" / "got").read_text() == "at last"
    assert len(requests(box)) == 2


@pytest.mark.parametrize("box", ["node:18", "node:22"], indirect=True)
def test_the_ways_a_script_can_ask(
    workspace: Path,  # noqa: F811
    go: Go,
    world: World,
) -> None:
    body = b"x" * 200_000
    path = "/o/r/releases/download/v1/way"
    ask = f"""
      const {{execFileSync}} = require('child_process');
      await fetch('data:text/plain,x');
      await fetch('data:text/plain,y');
      const read = (send) => new Promise((resolve) => send((res) => {{
        let size = 0;
        res.on('data', (x) => {{ size += x.length; }}).on('end', () =>
          resolve([res.statusCode, res.headers['content-type'], size]));
      }}));
      const bad = () => process.exit(4);
      const ways = [
        await read((f) => https.get('https://github.com{path}', f).on('error', bad)),
        await read((f) => https.get(new URL('https://github.com{path}'), {{}}, f).on('error', bad)),
        await read((f) => https.request({{host: 'github.com', path: '{path}'}}, f)
          .on('error', bad).end()),
        await read((f) => https.request({{protocol: 'https:', hostname: 'github.com', port: 443,
          method: 'get', path: '{path}'}}, f).on('error', bad).end()),
      ];
      const got = await fetch('https://github.com{path}').catch(bad);
      const {{byteLength}} = await got.arrayBuffer();
      ways.push([got.status, got.headers.get('content-type'), byteLength]);
      const esm = "import {{get}} from 'node:https'; get('https://github.com{path}', (res) => {{" +
        "let n = 0; res.on('data', (x) => {{ n += x.length }}).on('end', () => console.log(" +
        "JSON.stringify([res.statusCode, res.headers['content-type'], n]))) }})";
      ways.push(JSON.parse(execFileSync(process.execPath, ['--input-type=module', '-e', esm])));
      fs.mkdirSync(process.env.XDG_CACHE_HOME + '/own', {{recursive: true}});
      fs.writeFileSync('got', JSON.stringify(ways));"""
    world({f"https://github.com{path}": body})
    got = go(repo({"dl": downloading("dl", ask)}), "dl")
    assert got.exit_code == 0, got.stdout_tail + got.stderr_tail
    assert "[mpilot]" not in got.stderr_tail
    ways = json.loads((workspace / "node_modules" / "dl" / "got").read_text())
    assert ways == [[200, "text/x-test", len(body)]] * 6


def test_what_is_never_downloaded(
    box: DockerSandbox,  # noqa: F811
    go: Go,
    world: World,
) -> None:
    """Neither a secret in an address, nor from a host that is not on the list, not even through
    a redirect."""
    elsewhere = f"{GITHUB}/elsewhere"
    urls = [f"{GITHUB}/x?secret=1", "https://github.com/o/r/issues/new", "https://evil.example/x"]
    code = f"await Promise.all({json.dumps([*urls, elsewhere])}.map(ask));"
    ask = "const ask = (url) => new Promise((r) => https.get(url, r).on('error', r));"
    target = "https://evil.example/x"
    world(
        {**dict.fromkeys(urls, b"no"), elsewhere: {"status": 302, "location": target}},
    )
    got = go(repo({"dl": downloading("dl", f"{ask}{code}")}), "dl")
    assert [address for _, address, _ in requests(box)] == [elsewhere]
    assert "leads to https://evil.example, which is not allowed" in got.stderr_tail


@pytest.mark.network
@pytest.mark.parametrize(
    ("name", "version", "code"),
    [
        ("better-sqlite3", "11.10.0", "new (require('better-sqlite3'))(':memory:').close()"),
        ("sharp", "0.32.6", "require('sharp')"),
        ("electron", "31.7.7", "require('fs').accessSync(require('electron'))"),
    ],
)
def test_real_packages(
    client: docker.DockerClient,  # noqa: F811
    refs: dict[str, str],  # noqa: F811
    tmp_path: Path,
    run_id: RunId,  # noqa: F811
    workspace: Path,  # noqa: F811
    run: Runner,  # noqa: F811
    name: str,
    version: str,
    code: str,
) -> None:
    """Three programs that packages download with: prebuild-install, simple-get and got."""
    driver = driver_for(client, refs, tmp_path, resolve=system_resolve)
    spec = make_spec(
        run_id, refs["node:22"], workspace, cache_key=cache_key("node", {"x": b""}), disk_gb=3
    )
    sandbox = run(driver.create(spec))
    try:
        files = {"package.json": package("r", scripts={"test": "x"}, dependencies={name: version})}
        tree = BlobTree("0" * 40, blobs(files))
        HostWorkspace(workspace).replace_tree(tree.files)
        env = detect_env(tree, image_ref=lambda tag: f"{tag}@sha256:{'0' * 64}")
        host = HostWorkspace(workspace, sandbox=sandbox)
        got = run(install(sandbox, host, env, tree))
        assert f"[mpilot] {name}@{version} wants to download" in got.stderr_tail
        got = run(install(sandbox, host, env, tree, allow_downloads=frozenset({name})))
        assert got.exit_code == 0, got.stdout_tail + got.stderr_tail
        used = run(sandbox.exec(["node", "-e", code], timeout_s=60))
        assert used.exit_code == 0, (used.stderr_tail, got.stderr_tail)
    finally:
        run(sandbox.destroy())
