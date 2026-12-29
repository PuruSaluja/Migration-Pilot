"""P2-22a (SPEC §9.3): how an npm install is split into a fetch and an install without network.
What npm then does, and that nobody's code runs in the fetch, is `test_fetch_docker.py`."""

from __future__ import annotations

import asyncio
import json
import subprocess
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from mpilot.core.types import NetworkMode
from mpilot.detect.env import DetectOverrides, detect_env
from mpilot.models.artifacts import FileBlob
from mpilot.sandbox.base import ExecResult
from mpilot.testing.infra_doubles import BlobTree, FakeSandbox, MemoryWorkspace
from mpilot.verify.install import _GUARD, _OFFLINE, NPM_HOSTS, _clean_npmrc, _npm_command, install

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
    assert argv[:3] == ("/usr/local/bin/node", "-e", _GUARD)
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
    assert _clean_npmrc(text).decode().splitlines() == [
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
        ("npm ci --omit dev", None),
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
        ("", None),
    ],
)
def test_what_an_install_command_asks_for(cmd: str, expected: object) -> None:
    assert _npm_command(cmd) == expected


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


def test_a_refused_host_is_named() -> None:
    box = FakeSandbox(result=result(), fetch_result=result(1), denied=("npm.corp.example",))
    got, _, _ = installed({"package.json": MANIFEST}, box)
    assert "only the package registry can be reached; refused: npm.corp.example" in got.stderr_tail


def offline(cmd: str, cache: Path, tmp: Path) -> subprocess.CompletedProcess[str]:
    env = {"PATH": "/usr/bin:/bin", "npm_config_cache": str(cache), "TMPDIR": str(tmp)}
    return subprocess.run(  # noqa: S603  (fixed argv, test only)
        ["/bin/sh", "-c", _OFFLINE + cmd], env=env, capture_output=True, text=True, check=False
    )


def test_what_comes_before_the_install_command(tmp_path: Path) -> None:
    cache, tmp = tmp_path / "it's a cache", tmp_path / "tmp"
    tmp.mkdir()
    got = offline('echo "$npm_config_cache"; exit 3', cache, tmp)  # nothing was fetched
    assert (got.returncode, got.stdout) == (3, f"{cache}\n")

    index = cache / "_cacache" / "index-v5"
    index.mkdir(parents=True)
    (cache / "_cacache" / "content-v2").mkdir()
    (cache / "_cacache" / "content-v2" / "c").write_text("content")
    (index / "a").write_text("one")
    cmd = 'cd "$npm_config_cache/_cacache" && echo two > index-v5/a && cat index-v5/a content-v2/c'
    got = offline(f"{cmd}; exit 3", cache, tmp)
    assert (got.returncode, got.stdout) == (3, "two\ncontent")
    assert (index / "a").read_text() == "one"
    assert list(tmp.iterdir()) == []


def test_an_index_that_cannot_be_copied_is_not_passed_over(tmp_path: Path) -> None:
    """npm would say 0 and leave out the tools of an npm 6 lockfile."""
    (tmp_path / "_cacache" / "index-v5").mkdir(parents=True)
    got = offline("echo installed", tmp_path, tmp_path / "missing")
    assert got.returncode == 1
    assert got.stdout == ""
    assert "[mpilot] the index of the package cache could not be copied" in got.stderr


@pytest.mark.parametrize(
    "lock", [b"", b"[]", b"{", b'{"packages": ["x"]}', b"[" * 100_000, b"\xff"]
)
def test_an_unreadable_lockfile_is_npms_to_report(lock: bytes) -> None:
    box = FakeSandbox(result=result(), fetch_result=result(1))
    got, _, _ = installed({"package.json": MANIFEST, "package-lock.json": lock}, box)
    assert got.stderr_tail == "npm said"


def test_other_package_managers_still_install_as_before() -> None:
    _, box, _ = installed({"package.json": MANIFEST, "yarn.lock": b"# yarn lockfile v1\n"})
    assert box.fetches == []
    assert box.execs == [(("sh", "-c", "yarn install --frozen-lockfile"), NetworkMode.REGISTRY)]
