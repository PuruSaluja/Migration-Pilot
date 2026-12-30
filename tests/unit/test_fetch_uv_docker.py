"""P2-22h (SPEC §9.3): a uv install in which nobody else's code runs while the network is open.
The packages and the index are those of `test_fetch_pip_docker.py`: their build code, and that of
the tool they are built with, says when it runs."""

from __future__ import annotations

import base64
import json
from pathlib import Path

import pytest
from docker_helpers import NONE, Runner, client, run, run_id  # noqa: F401
from test_fetch_docker import blobs, box, in_cache, workspace  # noqa: F401
from test_fetch_pip_docker import FILES, INDEX, PYPROJECT, PYTHON, metadata, sdist, source, wheel
from test_install_docker import refs  # noqa: F401

from mpilot.detect.env import detect_env
from mpilot.sandbox.driver import DockerSandbox
from mpilot.sandbox.workspace import HostWorkspace
from mpilot.testing.infra_doubles import BlobTree
from mpilot.verify import fetch_uv
from mpilot.verify.fetch import LOADER
from mpilot.verify.fetch_uv import _SCRIPTS
from mpilot.verify.install import install

pytestmark = pytest.mark.docker

some_pythons = pytest.mark.parametrize("box", ["python:3.9", "python:3.13"], indirect=True)

#: `new` says what it needs in a way uv does not trust, `old` in an even older one. The backend of
#: `asks` asks for `wheel` when it runs, and was published with a line that uv repairs when it has
#: built a package, and cannot read when it is told. `inside` is built by uv itself.
OLD = ("Requires-Python: >=3.6.*", "Requires-Dist: dep (>=0.5.*)")
ASKS = source("asks", *OLD)
ASKS["backend.py"] += (
    b"\ndef get_requires_for_build_wheel(config_settings=None): return ['wheel']\n"
)
SERVED = {
    **FILES,
    "asks/asks-1.0.tar.gz": sdist("asks", {**ASKS, "PKG-INFO": metadata("asks", *OLD).encode()}),
    "wheel/wheel-1.0-py3-none-any.whl": wheel("wheel"),
    "editables/editables-1.0-py3-none-any.whl": wheel("editables"),
}
REPO = {
    **source("project", "Requires-Dist: new", "Requires-Dist: asks", "Requires-Dist: member"),
    "pyproject.toml": PYPROJECT
    + b'[project]\nname = "project"\nversion = "1.0"\nrequires-python = ">=3.9"\n'
    + b'dependencies = ["new==1.0", "asks", "member", "inside"]\n'
    + b'[dependency-groups]\ndev = ["extra"]\n'
    + b'[tool.uv.workspace]\nmembers = ["libs/*"]\n[tool.uv.sources]\nmember = {workspace = true}\n'
    + b"inside = {workspace = true}\n"
    + b'[[tool.uv.index]]\nurl = "http://127.0.0.1:8000/simple"\ndefault = true\n',
    **{f"libs/member/{k}": v for k, v in source("member", "Requires-Dist: dep").items()},
    "libs/member/pyproject.toml": PYPROJECT
    + b'[project]\nname = "member"\ndynamic = ["version", "dependencies"]\n'
    + b"[tool.setuptools.dynamic]\ndependencies = {file = ['needs.txt']}\n",
    "libs/member/needs.txt": b"dep\n",
    "libs/inside/pyproject.toml": b'[project]\nname = "inside"\nversion = "1.0"\n'
    + b'[build-system]\nrequires = ["uv_build"]\nbuild-backend = "uv_build"\n',
    "libs/inside/src/inside/__init__.py": b"",
    "pytest.ini": b"[pytest]\n",
    "tests/test_a.py": b"def test_a(): ...\n",
}


def serving(monkeypatch: pytest.MonkeyPatch, scripts: str) -> None:
    served = json.dumps({path: base64.b64encode(data).decode() for path, data in SERVED.items()})
    command = (*PYTHON, f"{INDEX}\n{LOADER}", served, scripts)
    monkeypatch.setattr(fetch_uv, "_UV", command)


@some_pythons
def test_source_packages_are_built_only_without_the_network(
    box: DockerSandbox,  # noqa: F811
    workspace: Path,  # noqa: F811
    run: Runner,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    serving(monkeypatch, json.dumps(_SCRIPTS))
    files = blobs(REPO)
    HostWorkspace(workspace).replace_tree(files)
    fetched: list[bytes] = []
    put_file = HostWorkspace.put_file

    def recording(self: HostWorkspace, rel: str, data: bytes) -> None:
        fetched.append(data)
        put_file(self, rel, data)

    monkeypatch.setattr(HostWorkspace, "put_file", recording)
    locks = []
    for update in (False, False, True):  # the first lockfile, a frozen install, a bump
        tree = BlobTree("0" * 40, files)
        env = detect_env(tree, image_ref=lambda tag: f"{tag}@sha256:{'0' * 64}")
        got = run(
            install(box, HostWorkspace(workspace, sandbox=box), env, tree, update_lock=update)
        )
        assert got.exit_code == 0, got.stdout_tail + got.stderr_tail
        assert in_cache(box) == ""
        locks.append((workspace / "uv.lock").read_bytes())
        files = {**files, **blobs({"uv.lock": locks[-1]})}
        run(box.exec(["rm", "-r", ".venv"], network=NONE, timeout_s=60)) if not update else None

    # `uv sync` without `--frozen` writes the lockfile again if it does not agree with it.
    assert fetched == [locks[0], locks[2]]
    assert locks[0] == locks[1] == locks[2]
    assert b"dependency-metadata" not in locks[0]
    assert b"9999" not in locks[0].partition(b'name = "member"')[2].partition(b"[[package]]")[0]

    code = "import new, old, asks, dep, extra, member, inside, project; "
    code += "print(new.built, old.built, asks.built, member.built, project.built)"
    said = run(box.exec([".venv/bin/python", "-c", code], network=NONE, timeout_s=30))
    assert said.stdout_tail.split() == ["True"] * 5, said
    ran = run(box.exec(["cat", "/tmp/ran"], network=NONE, timeout_s=30)).stdout_tail  # noqa: S108
    assert {"new", "old", "asks", "member", "project", "p"} <= set(ran.split())
    left = run(box.exec(["sh", "-c", "ls -d /tmp/tmp.*"], network=NONE, timeout_s=30))
    assert left.exit_code != 0, left.stdout_tail  # the copy of the cache is gone


@pytest.mark.parametrize("box", ["python:3.13"], indirect=True)
def test_plain_uv_does_run_them(
    box: DockerSandbox,  # noqa: F811
    workspace: Path,  # noqa: F811
    run: Runner,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The control for the test above: the same fetch, if the kernel lets programs start."""
    call = "    refuse_programs(by_handle=True)\n"
    [pip, (name, uv)] = _SCRIPTS
    assert uv.count(call) == 1
    serving(monkeypatch, json.dumps([pip, (name, uv.replace(call, ""))]))
    tree = BlobTree("0" * 40, blobs(REPO))
    HostWorkspace(workspace).replace_tree(tree.files)
    env = detect_env(tree, image_ref=lambda tag: f"{tag}@sha256:{'0' * 64}")
    run(install(box, HostWorkspace(workspace, sandbox=box), env, tree))
    assert "new" in in_cache(box)
