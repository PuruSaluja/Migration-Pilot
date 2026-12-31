"""P2-22a, P2-22b (SPEC §9.3): how an install with npm, pnpm or yarn classic is split into a
fetch and an install without network. What they then do, and that nobody's code runs in the
fetch, is `test_fetch_docker.py` and `test_fetch_pnpm_yarn_docker.py`."""

from __future__ import annotations

import asyncio
import json
import re
import subprocess
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest
import yaml

from mpilot.core.types import NetworkMode
from mpilot.detect.env import DetectOverrides, detect_env
from mpilot.models.artifacts import FileBlob
from mpilot.sandbox.base import ExecResult
from mpilot.testing.infra_doubles import BlobTree, FakeSandbox, MemoryWorkspace
from mpilot.verify.fetch_node import (
    _BEFORE_NPM,
    _BEFORE_PNPM,
    _BEFORE_YARN,
    _GUARD,
    _NPM_OPTIONS,
    _NPMRC,
    _PNPM_OPTIONS,
    _YARN_OPTIONS,
    NPM_HOSTS,
    _clean_npmrc,
    _clean_yarnrc,
    _read_command,
)
from mpilot.verify.install import install

MANIFEST = json.dumps({"name": "r", "scripts": {"test": "jest"}}).encode()
LOCK = json.dumps({"lockfileVersion": 3, "packages": {}}).encode()


def result(code: int = 0, seconds: float = 1.0) -> ExecResult:
    return ExecResult(
        exit_code=code, stdout_tail="", stderr_tail="npm said", duration_s=seconds, truncated=False
    )


def installed(
    files: Mapping[str, bytes | FileBlob],
    box: FakeSandbox | None = None,
    cmd: str | None = None,
    **kwargs: Any,
) -> tuple[ExecResult, FakeSandbox, MemoryWorkspace]:
    blobs = {
        path: data if isinstance(data, FileBlob) else FileBlob(mode="100644", data=data)
        for path, data in files.items()
    }
    tree = BlobTree("0" * 40, blobs)
    box = box or FakeSandbox(result=result())
    ws = MemoryWorkspace(dict(blobs), sandbox=box)
    user = DetectOverrides(install_cmd=cmd)
    env = detect_env(tree, image_ref=lambda tag: f"{tag}@sha256:{'0' * 64}", user=user)
    return asyncio.run(install(box, ws, env, tree, **kwargs)), box, ws


def test_a_repository_with_a_lockfile() -> None:
    box = FakeSandbox(result=result(), fetched={"package-lock.json": b"changed"})
    got, box, ws = installed({"package.json": MANIFEST, "package-lock.json": LOCK}, box)
    [(argv, _, hosts)] = box.fetches
    assert "ci" in argv
    assert hosts == NPM_HOSTS
    [((_, _, command), network)] = box.execs
    assert command.endswith("; npm ci")
    assert "npm_config_offline=true" in command
    assert network is NetworkMode.NONE
    assert ws.files["package-lock.json"].data == LOCK
    assert got.exit_code == 0
    assert got.duration_s == 2.0  # both parts


@pytest.mark.parametrize("name", ["package-lock.json", "npm-shrinkwrap.json"])
def test_the_first_lockfile_and_a_new_one_go_into_the_workspace(name: str) -> None:
    box = FakeSandbox(result=result(), fetched={name: b"made"})
    _, box, ws = installed({"package.json": MANIFEST}, box)
    assert "install" in box.fetches[0][0]
    assert ws.files[name].data == b"made"

    box = FakeSandbox(result=result(), fetched={name: b"new"})
    _, box, ws = installed({"package.json": MANIFEST, name: LOCK}, box, update_lock=True)
    assert "install" in box.fetches[0][0]
    assert box.execs[0][0][2].endswith("; npm install")
    assert ws.files[name].data == b"new"


def test_every_protection_is_on_the_command_line() -> None:
    """They overlap, so `test_fetch_docker.py` does not notice when one of them is missing."""
    _, box, _ = installed({"package.json": MANIFEST})
    argv = box.fetches[0][0]
    assert argv[:2] == ("/usr/local/bin/node", "-e")
    assert argv[2].startswith(_GUARD)
    assert {"--ignore-scripts", "--script-shell=/bin/true", "--git=/bin/false"} <= {*argv}


def test_a_failed_fetch_ends_the_install() -> None:
    box = FakeSandbox(result=result(), fetch_result=result(7))
    got, box, _ = installed({"package.json": MANIFEST}, box)
    assert got.exit_code == 7
    assert got.stderr_tail == "npm said"
    assert box.execs == []


def test_a_lockfile_that_cannot_be_written_is_a_failure() -> None:
    link = FileBlob(mode="120000", data=b"elsewhere")
    box = FakeSandbox(result=result(), fetched={"package-lock.json": b"made"})
    files = {"package.json": MANIFEST, "package-lock.json": link}
    got, box, ws = installed(files, box, update_lock=True)
    assert box.execs == []
    assert got.exit_code == 1
    assert "[mpilot] the new lockfile cannot be written" in got.stderr_tail
    assert ws.files["package-lock.json"] == link


def test_the_clean_copy_has_manifests_and_archives_only() -> None:
    files = {
        "package.json": MANIFEST,
        "package-lock.json": LOCK,
        "packages/a/package.json": b"{}",
        "vendor/x.tgz": b"\x00\xff",
        "vendor/Y.TAR.GZ": b"y",
        "src/index.js": b"secret",
        ".env": b"secret",
        "packages/a/.npmrc": b"git=/x",
        ".npmrc": b"git=./evil.sh\nregistry=https://registry.npmjs.org/\n",
    }
    link = {"packages/b/package.json": FileBlob(mode="120000", data=b"../a/package.json")}
    _, box, _ = installed({**files, **link})
    copy = box.fetches[0][1]
    kept = {"package.json", "package-lock.json", "packages/a/package.json"}
    assert copy.keys() == {*kept, "vendor/x.tgz", "vendor/Y.TAR.GZ", ".npmrc"}
    assert copy["vendor/x.tgz"].data == b"\x00\xff"
    assert copy[".npmrc"].data == b"registry=https://registry.npmjs.org/\n"


def test_a_folder_called_npmrc_is_no_settings_file() -> None:
    _, box, _ = installed({"package.json": MANIFEST, ".npmrc/package.json": b"{}"})
    assert box.fetches[0][1].keys() == {"package.json", ".npmrc/package.json"}


def test_only_harmless_settings_are_kept() -> None:
    text = """
        # registry=https://comment/
        registry = https://registry.npmjs.org/
        @scope:registry=https://registry.npmjs.org/
        legacy-peer-deps=true
        omit[]=dev
        engine-strict
        git=/workspace/evil.sh
        script-shell=/x
        ignore-scripts=false
        node-options=--require ./x.js
        node-gyp=./x
        cache=/x
        x@scope:registry=https://example.com/
        userconfig=./x
        package-lock=false
        install-links=true
        color=false
        //registry.npmjs.org/:_authToken=${NPM_TOKEN}
        tag=${SECRET}
        [section]
    """
    assert _clean_npmrc(text, _NPMRC).decode().splitlines() == [
        "registry=https://registry.npmjs.org/",
        "@scope:registry=https://registry.npmjs.org/",
        "legacy-peer-deps=true",
        "omit[]=dev",
        "engine-strict",
        "package-lock=false",
        "install-links=true",
    ]


@pytest.mark.parametrize(
    ("cmd", "expected"),
    [
        ("npm ci", ("ci", [])),
        ("npm i --no-audit", ("install", ["--no-audit"])),
        ("npm --legacy-peer-deps ci --omit=dev", ("ci", ["--legacy-peer-deps", "--omit=dev"])),
        ("npm install --no-save --loglevel=error", ("install", ["--no-save", "--loglevel=error"])),
        ("npm ci --force=true", ("ci", ["--force=true"])),
        ("npm install left-pad", None),
        ("npm ci --loglevel", None),
        ("npm ci --omit", None),
        ("npm ci --omit dev", ("ci", ["--omit=dev"])),
        ("npm ci --omit --audit", None),
        ("npm ci --audit --unknown", None),
        ("npm install -g", None),
        ("npm ci --git=./x", None),
        ("npm ci --script-shell=/x", None),
        ("npm ci --prefix=web", None),
        ("npm ci && npm run build", None),
        ("cd web && npm ci", None),
        ("npm run setup", None),
        ("CI=1 npm ci", None),
        ("npm ci '", None),
        ("npm", None),
        ("pnpm install", None),
        ("", None),
    ],
)
def test_what_an_install_command_asks_for(cmd: str, expected: object) -> None:
    verbs = {"ci": "ci", "install": "install", "i": "install"}
    assert _read_command(cmd, "npm", verbs, _NPM_OPTIONS) == expected


def test_the_owners_options_are_used_for_the_fetch_too() -> None:
    files = {"package.json": MANIFEST, "package-lock.json": LOCK}
    _, box, _ = installed(files, cmd="npm install --legacy-peer-deps")
    argv = box.fetches[0][0]
    assert argv.index("install") < argv.index("--legacy-peer-deps") < argv.index("--ignore-scripts")
    assert box.execs[0][0][2].endswith("; npm install --legacy-peer-deps")

    _, box, _ = installed(files, cmd="npm ci", update_lock=True)
    assert "install" in box.fetches[0][0]  # `ci` would refuse the old lockfile


@pytest.mark.parametrize("fails", ["fetch", "install"])
def test_a_command_that_is_not_understood_is_said_when_it_fails(fails: str) -> None:
    files = {"package.json": MANIFEST, "package-lock.json": LOCK}
    box = FakeSandbox(result=result(int(fails == "install")), fetch_result=result(fails == "fetch"))
    got, box, _ = installed(files, box, cmd="cd web && npm ci")
    assert "ci" in box.fetches[0][0]
    assert got.stderr_tail.endswith("not a plain npm install: fetched for `npm ci`")

    got, _, _ = installed(files, cmd="cd web && npm ci")
    assert got.stderr_tail == "npm said"


def test_what_the_fetch_said_is_told_when_the_install_fails() -> None:
    files = {"package.json": MANIFEST, "package-lock.json": LOCK}
    said = result().model_copy(update={"stderr_tail": "Building x\n[mpilot] a may not install\nok"})
    got, _, _ = installed(files, FakeSandbox(result=result(1), fetch_result=said))
    assert got.stderr_tail == "npm said\n[mpilot] a may not install"
    got, _, _ = installed(files, FakeSandbox(result=result(), fetch_result=said))
    assert got.stderr_tail == "npm said"


def test_packages_from_git_are_named() -> None:
    specs = {
        "a": "git+https://example.com/a.git",
        "b": "github:x/b",
        "c": "x/c#main",
        "d": "git@github.com:x/d.git",
        "e": "gist:123",
        "no1": "^1.0.0",
        "no2": "file:./x/y",
        "no3": "./x/y",
        "no4": "npm:@x/y@1.0.0",
        "no5": "https://example.com/x/y.tgz",
        "no6": "~/x/y",
        "no7": 5,
    }
    manifest = json.dumps({"scripts": {"test": "jest"}, "devDependencies": specs}).encode()
    entry = {"resolved": "git+ssh://git@github.com/x/deep.git#1"}
    packages = {"node_modules/z/node_modules/@s/deep": entry, "node_modules/ok": {"resolved": "x"}}
    lock = json.dumps({"packages": packages}).encode()
    box = FakeSandbox(result=result(), fetch_result=result(1))
    got, _, _ = installed({"package.json": manifest, "package-lock.json": lock}, box)
    assert got.stderr_tail.endswith("cannot be installed yet: @s/deep, a, b, c, d, e")

    files = {
        "package.json": MANIFEST,
        "package-lock.json": LOCK,
        "node_modules/x/package.json": manifest,
    }
    got, _, _ = installed(files, FakeSandbox(result=result(), fetch_result=result(1)))
    assert got.stderr_tail == "npm said"  # a committed node_modules asks for nothing


def test_a_refused_host_is_named() -> None:
    box = FakeSandbox(result=result(), fetch_result=result(1), denied=("npm.corp.example",))
    got, _, _ = installed({"package.json": MANIFEST}, box)
    assert "only the package registry can be reached; refused: npm.corp.example" in got.stderr_tail


def offline(before: str, cmd: str, cache: Path, tmp: Path) -> subprocess.CompletedProcess[str]:
    env = {"PATH": "/usr/bin:/bin", "npm_config_cache": str(cache), "TMPDIR": str(tmp)}
    return subprocess.run(  # noqa: S603  (fixed argv, test only)
        ["/bin/sh", "-c", before + cmd], env=env, capture_output=True, text=True, check=False
    )


def test_what_comes_before_the_install_command(tmp_path: Path) -> None:
    cache, tmp = tmp_path / "it's a cache", tmp_path / "tmp"
    tmp.mkdir()
    got = offline(
        _BEFORE_NPM, 'echo "$npm_config_cache"; exit 3', cache, tmp
    )  # nothing was fetched
    assert (got.returncode, got.stdout) == (3, f"{cache}\n")

    index = cache / "_cacache" / "index-v5"
    index.mkdir(parents=True)
    (cache / "_cacache" / "content-v2").mkdir()
    (cache / "_cacache" / "content-v2" / "c").write_text("content")
    (index / "a").write_text("one")
    cmd = 'cd "$npm_config_cache/_cacache" && echo two > index-v5/a && cat index-v5/a content-v2/c'
    got = offline(_BEFORE_NPM, f"{cmd}; exit 3", cache, tmp)
    assert (got.returncode, got.stdout) == (3, "two\ncontent")
    assert (index / "a").read_text() == "one"
    assert list(tmp.iterdir()) == []


def test_an_index_that_cannot_be_copied_is_not_passed_over(tmp_path: Path) -> None:
    """npm would say 0 and leave out the tools of an npm 6 lockfile."""
    (tmp_path / "_cacache" / "index-v5").mkdir(parents=True)
    got = offline(_BEFORE_NPM, "echo installed", tmp_path, tmp_path / "missing")
    assert got.returncode == 1
    assert got.stdout == ""
    assert "[mpilot] the package cache could not be prepared" in got.stderr


@pytest.mark.parametrize(
    "lock", [b"", b"[]", b"{", b'{"packages": ["x"]}', b"[" * 100_000, b"\xff"]
)
def test_an_unreadable_lockfile_is_npms_to_report(lock: bytes) -> None:
    box = FakeSandbox(result=result(), fetch_result=result(1))
    got, _, _ = installed({"package.json": MANIFEST, "package-lock.json": lock}, box)
    assert got.stderr_tail == "npm said"


PNPM_LOCK = b"lockfileVersion: '9.0'\n"
YARN_LOCK = b"# yarn lockfile v1\n"


def test_yarn_berry_installs_without_the_network() -> None:
    settings = b"yarnPath: .yarn/releases/yarn-3.8.7.cjs\n"
    files = {"package.json": MANIFEST, "yarn.lock": b"", ".yarnrc.yml": settings}
    _, box, _ = installed(files)
    [(argv, _, hosts)] = box.fetches
    assert "/opt/yarn-berry/3.js" in argv
    assert hosts == NPM_HOSTS
    [((_, _, command), network)] = box.execs
    assert command.endswith("; yarn install --immutable")
    assert network is NetworkMode.NONE


def test_without_a_fetch_nothing_is_installed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("mpilot.verify.install.plan_node_fetch", lambda *_: None)
    box = FakeSandbox(result=result())
    with pytest.raises(ValueError, match="no fetch for npm"):
        installed({"package.json": MANIFEST}, box)
    assert (box.execs, box.fetches) == ([], [])


@pytest.mark.parametrize("name", ["uv.lock", "poetry.lock", "pdm.lock"])
def test_other_pythons_install_without_the_network(name: str) -> None:
    files = {"pyproject.toml": b"[project]\nname='x'\nversion='1'\n", name: b"", "pytest.ini": b""}
    _, box, _ = installed(files)
    assert len(box.fetches) == 1
    [(_, network)] = box.execs
    assert network is NetworkMode.NONE


# --- pnpm ----------------------------------------------------------------------------------------


def test_pnpm_with_a_lockfile() -> None:
    box = FakeSandbox(result=result(), fetched={"pnpm-lock.yaml": b"changed"})
    _, box, ws = installed({"package.json": MANIFEST, "pnpm-lock.yaml": PNPM_LOCK}, box)
    assert ws.files["pnpm-lock.yaml"].data == PNPM_LOCK
    [(argv, _, hosts)] = box.fetches
    assert argv[2].startswith(_GUARD)
    assert argv[5:] == ("fetch", "--ignore-scripts", "--ignore-pnpmfile")
    assert hosts == NPM_HOSTS
    [((_, _, command), network)] = box.execs
    assert command == f"{_BEFORE_PNPM}pnpm install --frozen-lockfile"
    assert network is NetworkMode.NONE


@pytest.mark.parametrize("files", [{}, {"pnpm-lock.yaml": PNPM_LOCK}], ids=["first", "bump"])
def test_pnpm_that_writes_a_lockfile(files: Mapping[str, bytes]) -> None:
    box = FakeSandbox(result=result(), fetched={"pnpm-lock.yaml": b"new"})
    workspace = {"package.json": MANIFEST, "pnpm-workspace.yaml": b"packages: [a]\n", **files}
    _, box, ws = installed(workspace, box, update_lock=bool(files))
    argv = box.fetches[0][0]
    assert argv[5] == "install"
    assert "--no-frozen-lockfile" in argv
    assert "--config.enable-modules-dir=false" in argv
    assert "--ignore-pnpmfile" in argv
    assert ws.files["pnpm-lock.yaml"].data == b"new"


def test_pnpm_options_of_the_owner() -> None:
    files = {"package.json": MANIFEST, "pnpm-lock.yaml": PNPM_LOCK}
    _, box, _ = installed(files, cmd="pnpm install --frozen-lockfile --prod --shamefully-hoist")
    assert box.fetches[0][0][5:7] == ("fetch", "--prod")
    assert "--shamefully-hoist" not in box.fetches[0][0]  # `pnpm fetch` does not know it

    _, box, _ = installed(files, cmd="pnpm i --no-frozen-lockfile --node-linker hoisted")
    assert box.fetches[0][0][5:7] == ("install", "--node-linker=hoisted")
    assert box.fetches[0][0].count("--no-frozen-lockfile") == 1

    box = FakeSandbox(result=result(1), fetch_result=result())
    got, _, _ = installed(files, box, cmd="pnpm -r install")
    assert got.stderr_tail.endswith("not a plain pnpm install: fetched for `pnpm fetch`")


def test_the_clean_copy_for_pnpm() -> None:
    settings = {
        "packages": ["packages/*"],
        "catalog": {"react": "18.0.0"},
        "patchedDependencies": {"a@1": "./patches/a.patch", "b@1": 5, "c@1": "../outside"},
        "configDependencies": {"pnpm-plugin-x": "1.0.0+sha512-x"},
        "autoInstallPeers": False,
        "nodeLinker": "hoisted",
        "pnpmfile": "./evil.cjs",
        "globalPnpmfile": "./evil.cjs",
        "ignorePnpmfile": False,
        "scriptShell": "./evil.sh",
        "storeDir": "/elsewhere",
        "useNodeVersion": "20.0.0",
        5: "x",
    }
    manifest = {
        "scripts": {"test": "jest"},
        "pnpm": {"patchedDependencies": {"d@1": "patches/d.patch"}},
    }
    npmrc = b"node-linker=hoisted\npnpmfile=./evil.cjs\nstore-dir=/x\nlegacy-peer-deps=true\n"
    files = {
        "package.json": json.dumps(manifest).encode(),
        "pnpm-lock.yaml": PNPM_LOCK,
        "pnpm-workspace.yaml": yaml.safe_dump(settings).encode(),
        "packages/a/package.json": b"{}",
        ".npmrc": npmrc,
        "patches/a.patch": b"a",
        "patches/d.patch": b"d",
        "patches/other.patch": b"x",
        ".pnpmfile.cjs": b"evil",
        "src/index.js": b"secret",
    }
    _, box, _ = installed(files)
    copy = box.fetches[0][1]
    left_out = {"patches/other.patch", ".pnpmfile.cjs", "src/index.js"}
    assert copy.keys() == files.keys() - left_out
    assert copy[".npmrc"].data == b"node-linker=hoisted\nlegacy-peer-deps=true\n"
    kept = {
        *("packages", "catalog", "patchedDependencies", "configDependencies"),
        *("autoInstallPeers", "nodeLinker"),
    }
    assert json.loads(copy["pnpm-workspace.yaml"].data) == {key: settings[key] for key in kept}


@pytest.mark.parametrize(
    "text",
    [b"packages: [", b"[]", b"", b"\xff", b"a: 2020-99-99", b"[" * 5000, b"overrides: &a {x: *a}"],
)
def test_an_unusable_pnpm_workspace_file_is_left_out(text: bytes) -> None:
    files = {"package.json": MANIFEST, "pnpm-lock.yaml": PNPM_LOCK, "pnpm-workspace.yaml": text}
    _, box, _ = installed(files)
    assert "pnpm-workspace.yaml" not in box.fetches[0][1]


def test_a_patch_cannot_bring_in_a_settings_file() -> None:
    names = [".npmrc", ".pnpmfile.cjs", "pnpm-workspace.yaml", "packages/a/.npmrc", "x.PATCH"]
    manifest = {
        "scripts": {"test": "jest"},
        "pnpm": {"patchedDependencies": {f"p{n}@1": name for n, name in enumerate(names)}},
    }
    files = {
        "package.json": json.dumps(manifest).encode(),
        "pnpm-lock.yaml": PNPM_LOCK,
        ".npmrc": b"pnpmfile=./evil.cjs\nstore-dir=/cache/x\n",
        ".pnpmfile.cjs": b"evil",
        "pnpm-workspace.yaml": b"storeDir: /cache/x\na: 2020-99-99\n",
        "packages/a/.npmrc": b"script-shell=./evil.sh\n",
        "x.PATCH": b"x",
    }
    _, box, _ = installed(files)
    assert box.fetches[0][1].keys() == {"package.json", "pnpm-lock.yaml"}


def test_plugins_are_kept_under_what_was_asked_for() -> None:
    def folder(version: str | None, in_manifest: str = "") -> tuple[str, str]:
        plugins = f"configDependencies: {{pnpm-plugin-x: {version}}}\n" if version else ""
        workspace = f"packages: [a]\n{plugins}".encode()
        config = {"configDependencies": {"pnpm-plugin-x": in_manifest}} if in_manifest else {}
        manifest = json.dumps({**json.loads(MANIFEST), "pnpm": config}).encode()
        files = {"package.json": manifest, "pnpm-workspace.yaml": workspace}
        _, box, _ = installed({**files, "pnpm-lock.yaml": PNPM_LOCK})
        script, command = box.fetches[0][0][2], box.execs[0][0][2]
        assert "@PLUGINS@" not in script + command
        kept = re.findall(r"/cache/pnpm-config/([0-9a-f]{64})'", script)
        assert ("pnpm-config" in script) is bool(kept)
        return "".join(kept), command

    one, command = folder("1.0.0+sha512-x")
    assert f"cp -R /cache/pnpm-config/{one} node_modules/.pnpm-config" in command
    assert command.endswith("pnpm install --frozen-lockfile")
    assert folder("1.0.0+sha512-y")[0] != one
    assert folder(None) == ("", f"{_BEFORE_PNPM}pnpm install --frozen-lockfile")
    assert folder(None, "1.0.0+sha512-x") == (one, command)
    assert folder("1.0.0+sha512-x", "2.0.0+sha512-z") == (one, command)  # the workspace file wins


@pytest.mark.parametrize("lock", ["package-lock.json", "pnpm-lock.yaml", "yarn.lock"])
def test_nothing_of_a_committed_node_modules_is_in_the_clean_copy(lock: str) -> None:
    """pnpm would take the plugin for installed, and it would be kept for other runs."""
    plugin = "node_modules/.pnpm-config/pnpm-plugin-x"
    files = {
        "package.json": MANIFEST,
        lock: LOCK,
        "node_modules_not/package.json": b"{}",
        f"{plugin}/package.json": b"{}",
        f"{plugin}/x.tar": b"evil",
        "packages/a/node_modules/b/package.json": b"{}",
    }
    _, box, _ = installed(files)
    assert box.fetches[0][1].keys() == {"package.json", lock, "node_modules_not/package.json"}


# --- yarn classic --------------------------------------------------------------------------------


def test_yarn_with_a_lockfile() -> None:
    box = FakeSandbox(result=result(), fetched={"yarn.lock": b"changed"})
    _, box, ws = installed({"package.json": MANIFEST, "yarn.lock": YARN_LOCK}, box)
    assert ws.files["yarn.lock"].data == YARN_LOCK
    argv = box.fetches[0][0]
    assert argv[2].startswith(_GUARD)
    assert "process.env.YARN_IGNORE_PATH = '1'" in argv[2]
    assert argv[5:] == ("install", "--frozen-lockfile", "--ignore-scripts", "--non-interactive")
    [((_, _, command), network)] = box.execs
    assert command == f"{_BEFORE_YARN}yarn install --frozen-lockfile"
    assert network is NetworkMode.NONE


def test_yarn_that_writes_a_lockfile() -> None:
    box = FakeSandbox(result=result(), fetched={"yarn.lock": b"new"})
    files = {"package.json": MANIFEST, "yarn.lock": YARN_LOCK}
    _, box, ws = installed(files, box, update_lock=True)
    assert "--frozen-lockfile" not in box.fetches[0][0]
    assert ws.files["yarn.lock"].data == b"new"

    cmd = "yarn --frozen-lockfile --pure-lockfile --ignore-engines"
    _, box, _ = installed(files, cmd=cmd, update_lock=True)
    assert box.fetches[0][0][5:7] == ("install", "--ignore-engines")

    box = FakeSandbox(result=result(1), fetch_result=result())
    got, _, _ = installed(files, box, cmd="yarn setup")
    note = "not a plain yarn install: fetched for `yarn install --frozen-lockfile`"
    assert got.stderr_tail.endswith(note)


def test_the_clean_copy_for_yarn() -> None:
    files = {
        "package.json": MANIFEST,
        "packages/a/package.json": b"{}",
        "yarn.lock": YARN_LOCK,
        ".yarnrc": b'registry "https://registry.yarnpkg.com"\nyarn-path "./evil.js"\n',
        ".npmrc": b"registry=https://registry.npmjs.org/\ngit=./evil.sh\n",
        "evil.js": b"evil",
        "mirror/x-1.0.0.tgz": b"x",
    }
    _, box, _ = installed(files)
    copy = box.fetches[0][1]
    assert copy.keys() == files.keys() - {"evil.js"}
    assert copy[".yarnrc"].data == b'"registry" "https://registry.yarnpkg.com"\n'
    assert copy[".npmrc"].data == b"registry=https://registry.npmjs.org/\n"


def test_only_harmless_yarn_settings_are_kept() -> None:
    text = """
# registry "https://comment"
registry "https://registry.yarnpkg.com"
"@scope:registry" "https://registry.npmjs.org"
yarn-offline-mirror "./mirror"
yarn-offline-mirror "/cache/yarn/v6/x"
yarn-offline-mirror "a/../../x"
--install.ignore-engines true
--ignore-optional true
network-timeout 60000
yarn-path "./evil.js"
yarnPath: ./evil.js
"yarn-path" "./evil.js"
--install.modules-folder "/x"
--cwd /x
cache-folder "/x"
script-shell "/x"
registry "a" yarn-path "b"
nested:
  registry "https://nested"
"""
    assert _clean_yarnrc(text).decode().splitlines() == [
        '"registry" "https://registry.yarnpkg.com"',
        '"@scope:registry" "https://registry.npmjs.org"',
        '"yarn-offline-mirror" "./mirror"',
        '"--install.ignore-engines" true',
        '"--ignore-optional" true',
        '"network-timeout" 60000',
    ]


@pytest.mark.parametrize(
    ("cmd", "expected"),
    [
        ("yarn", []),
        ("yarn install --network-timeout 100000", ["--network-timeout=100000"]),
        ("yarn --production=false", ["--production=false"]),
        ("yarn install --modules-folder x", None),
        ("yarn install --use-yarnrc=x", None),
        ("yarn add x", None),
        ("yarn && yarn build", None),
    ],
)
def test_what_a_yarn_command_asks_for(cmd: str, expected: list[str] | None) -> None:
    got = _read_command(cmd, "yarn", {"install": "install", "": "install"}, _YARN_OPTIONS)
    assert got == (None if expected is None else ("install", expected))


@pytest.mark.parametrize("option", ["--pnpmfile=./x.cjs", "--no-ignore-pnpmfile", "--config.a=b"])
def test_options_that_could_load_code_are_not_passed_on(option: str) -> None:
    cmd = f"pnpm install {option}"
    assert _read_command(cmd, "pnpm", {"install": "install"}, _PNPM_OPTIONS) is None


def test_packages_from_git_in_other_lockfiles() -> None:
    pnpm = b"""lockfileVersion: '9.0'
packages:
  '@s/one@https://codeload.github.com/x/one/tar.gz/abc':
    resolution: {tarball: https://codeload.github.com/x/one/tar.gz/abc}
  two@git+https://example.com/two.git#abc:
    resolution: {commit: abc, repo: https://example.com/two.git, type: git}
  '@s/three@1.0.0':
    resolution: {integrity: sha512-x}
"""
    yarn = b"""# yarn lockfile v1
"@s/one@github:x/one":
  version "1.0.0"
  resolved "https://codeload.github.com/x/one/tar.gz/abc"

three@^1.0.0:
  version "1.0.0"
  resolved "https://registry.yarnpkg.com/three/-/three-1.0.0.tgz#abc"

"two@git+https://example.com/two.git":
  version "1.0.0"
  resolved "git+https://example.com/two.git#abc"
"""
    for name, lock in (("pnpm-lock.yaml", pnpm), ("yarn.lock", yarn)):
        box = FakeSandbox(result=result(), fetch_result=result(1))
        got, _, _ = installed({"package.json": MANIFEST, name: lock}, box)
        assert got.stderr_tail.endswith("cannot be installed yet: @s/one, two"), name


def test_yarn_gets_links_to_the_cached_packages(tmp_path: Path) -> None:
    cache, tmp = tmp_path / "cache", tmp_path / "tmp"
    tmp.mkdir()
    before = _BEFORE_YARN.replace("/cache/yarn/v6", str(cache))
    cmd = 'cat "$YARN_CACHE_FOLDER"/v6/*/f; mkdir "$YARN_CACHE_FOLDER/v6/new"; exit 3'
    assert offline(before, cmd, cache, tmp).returncode == 3  # nothing was fetched

    for name in ("a", "b c"):
        (cache / name).mkdir(parents=True)
        (cache / name / "f").write_text(f"{name}.")
    got = offline(before, cmd, cache, tmp)
    assert (got.returncode, got.stdout) == (3, "a.b c.")
    assert {p.name for p in cache.iterdir()} == {"a", "b c"}
    assert list(tmp.iterdir()) == []

    (tmp_path / ".pnp.js").write_text("an old one, from /cache/yarn/v6")
    assert offline(before, f"cd '{tmp_path}'", cache, tmp).returncode == 0
    cmd = f"""cd '{tmp_path}' && echo "path '$YARN_CACHE_FOLDER/v6/a'" > .pnp.js"""
    got = offline(before, cmd, cache, tmp)
    assert got.returncode == 1  # those packages are gone after the install
    assert "[mpilot] yarn with .pnp.js instead of node_modules is not supported" in got.stderr
    assert list(tmp.iterdir()) == []

    got = offline(before, "echo installed", cache, tmp_path / "missing")
    assert (got.returncode, got.stdout) == (1, "")
    assert "[mpilot] the package cache could not be prepared" in got.stderr
