"""P2-22i (SPEC §9.3): a PDM install in which nobody else's code runs while the network is open.
The packages and the index are those of `test_fetch_poetry_docker.py`: their build code, and that
of the tool they are built with, says when it runs. So does a plugin, and the project's scripts."""

from __future__ import annotations

import base64
import json
import tomllib
from collections.abc import Mapping
from pathlib import Path

import pytest
from docker_helpers import NONE, Runner, client, run, run_id  # noqa: F401
from test_fetch_docker import blobs, box, in_cache, workspace  # noqa: F401
from test_fetch_pip_docker import INDEX, PYPROJECT, RAN, metadata, sdist, source, wheel
from test_fetch_poetry_docker import SERVED
from test_install_docker import refs  # noqa: F401

from mpilot.detect.env import DetectOverrides, detect_env
from mpilot.sandbox.driver import DockerSandbox
from mpilot.sandbox.workspace import HostWorkspace
from mpilot.testing.infra_doubles import BlobTree
from mpilot.verify import fetch_pdm
from mpilot.verify.fetch import LOADER
from mpilot.verify.fetch_pdm import _PYTHON, _SCRIPTS
from mpilot.verify.install import install

pytestmark = pytest.mark.docker

some_pythons = pytest.mark.parametrize("box", ["python:3.9", "python:3.13"], indirect=True)
one_python = pytest.mark.parametrize("box", ["python:3.13"], indirect=True)

SOURCE = b"""[[tool.pdm.source]]
name = "pypi"
url = "http://127.0.0.1:8000/simple"
verify_ssl = false
"""
TESTS = {"pytest.ini": b"[pytest]\n", "tests/test_a.py": b"def test_a(): ...\n"}
#: Flit's way to say it: PDM would read the version from the code.
FLIT = {
    **source("flat"),
    "PKG-INFO": metadata("flat", "Requires-Dist: dep").encode(),
    "pyproject.toml": PYPROJECT + b'[tool.flit.metadata]\nmodule = "flat"\nrequires = ["dep"]\n',
    "flat.py": b'"""Flat."""\n__version__ = "1.0"\n',
}
PLUGIN = {
    "plugged.py": f"{RAN}\nran('plug')\ndef plugin(core): pass\n",
    "plug-1.0.dist-info/entry_points.txt": "[pdm.plugin]\nx = plugged:plugin\n",
}
SERVED = {
    **SERVED,
    "flat/flat-1.0.tar.gz": sdist("flat", FLIT),
    "plug/plug-1.0-py3-none-any.whl": wheel("plug", more=PLUGIN),
}
REPO = {
    **source("project", "Requires-Dist: new", "Requires-Dist: asks", "Requires-Dist: flat"),
    "pyproject.toml": PYPROJECT
    + b"""[project]
name = "project"
version = "1.0"
requires-python = ">=3.9"
dependencies = ["new==1.0", "asks", "flat"]
[project.optional-dependencies]
more = ["unused @ file:///${PROJECT_ROOT}/libs/unused", "tool"]
[dependency-groups]
dev = ["extra"]
[tool.pdm.dev-dependencies]
test = ["-e file:///${PROJECT_ROOT}/libs/member#egg=member"]
[tool.pdm.scripts]
pre_lock = "sh -c 'echo script >> /tmp/ran; (echo script >> /cache/ran) || true'"
post_install = "sh -c 'echo script >> /tmp/ran; (echo script >> /cache/ran) || true'"
"""
    + SOURCE,
    **{f"libs/member/{k}": v for k, v in source("member", "Requires-Dist: dep").items()},
    "libs/member/pyproject.toml": PYPROJECT
    + b'[project]\nname = "member"\ndynamic = ["version", "dependencies"]\n'
    + b"[tool.setuptools.dynamic]\ndependencies = {file = ['needs.txt']}\n",
    "libs/member/needs.txt": b"dep\n",
    # Not installed, but in the lockfile; and only its own build says which version it is.
    "libs/unused/backend.py": source("unused", "Requires-Dist: dep")["backend.py"],
    "libs/unused/pyproject.toml": PYPROJECT.replace(b'["buildtool"]', b'["buildtool", "rare"]')
    + b'[project]\nname = "unused"\ndynamic = ["version"]\ndependencies = ["dep"]\n',
    **TESTS,
}


def serving(
    monkeypatch: pytest.MonkeyPatch, scripts: str, packages: Mapping[str, bytes] = SERVED
) -> None:
    served = json.dumps({path: base64.b64encode(data).decode() for path, data in packages.items()})
    # An hour can go by before the install: what PDM itself remembers is too old by then.
    index = INDEX.replace("max-age=600", "max-age=0")
    command = (_PYTHON, "-I", "-c", f"{index}\n{LOADER}", served, scripts)
    monkeypatch.setattr(fetch_pdm, "_PDM", command)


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
    locks = []
    for update in (False, False, True):  # the first lockfile, a frozen install, a bump
        tree = BlobTree("0" * 40, files)
        env = detect_env(tree, image_ref=lambda tag: f"{tag}@sha256:{'0' * 64}")
        got = run(
            install(box, HostWorkspace(workspace, sandbox=box), env, tree, update_lock=update)
        )
        assert got.exit_code == 0, got.stdout_tail + got.stderr_tail
        assert in_cache(box) == ""
        locks.append((workspace / "pdm.lock").read_bytes())
        files = {**files, **blobs({"pdm.lock": locks[-1]})}
        run(box.exec(["rm", "-r", ".venv"], network=NONE, timeout_s=60)) if not update else None

    assert locks[0] == locks[1] == locks[2]
    assert b"9999" not in locks[0]

    code = "import new, old, asks, flat, dep, extra, member, project; "
    code += "print(*(x.built for x in (new, old, asks, flat, member, project)))"
    said = run(box.exec([".venv/bin/python", "-c", code], network=NONE, timeout_s=30))
    assert said.stdout_tail.split() == ["True"] * 6, said
    ran = run(box.exec(["cat", "/tmp/ran"], network=NONE, timeout_s=30)).stdout_tail  # noqa: S108
    assert {"new", "old", "asks", "flat", "member", "unused", "p", "script"} <= set(ran.split())
    left = run(box.exec(["sh", "-c", "ls -d /tmp/tmp.*"], network=NONE, timeout_s=30))
    assert left.exit_code != 0, left.stdout_tail  # PDM's own cache is gone


@one_python
@pytest.mark.parametrize("kernel", [False, True])
def test_plain_pdm_does_run_them(
    box: DockerSandbox,  # noqa: F811
    workspace: Path,  # noqa: F811
    run: Runner,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    kernel: bool,
) -> None:
    """The control for the test above: the same fetch with PDM as it is. If the kernel refuses
    programs, that alone is enough for builds and scripts, which are programs."""
    [pip, answers, offline, (name, pdm)] = _SCRIPTS
    replace, refuse = "    replace_what_runs_code(known)\n", "    refuse_programs()\n"
    assert pdm.count(replace) == pdm.count(refuse) == 1
    pdm = pdm.replace(replace, "").replace(refuse, refuse if kernel else "")
    serving(monkeypatch, json.dumps([pip, answers, offline, (name, pdm)]))
    tree = BlobTree("0" * 40, blobs(REPO))
    HostWorkspace(workspace).replace_tree(tree.files)
    env = detect_env(tree, image_ref=lambda tag: f"{tag}@sha256:{'0' * 64}")
    got = run(install(box, HostWorkspace(workspace, sandbox=box), env, tree))
    assert got.exit_code != 0 or not kernel, got.stdout_tail
    ran = in_cache(box).split()
    assert not ran if kernel else {"new", "p"} <= set(ran), (ran, got)


@one_python
def test_plugins_run_only_without_the_network(
    box: DockerSandbox,  # noqa: F811
    workspace: Path,  # noqa: F811
    run: Runner,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    serving(monkeypatch, json.dumps(_SCRIPTS))
    pyproject = b'[project]\nname = "x"\nversion = "1"\nrequires-python = ">=3.9"\n'
    pyproject += b'dependencies = ["dep"]\n[tool.pdm]\ndistribution = false\nplugins = ["plug"]\n'
    files = blobs({**TESTS, "pyproject.toml": pyproject + SOURCE})
    HostWorkspace(workspace).replace_tree(files)
    tree = BlobTree("0" * 40, files)
    user = DetectOverrides(install_cmd="pdm install --plugins && pdm install")
    env = detect_env(tree, image_ref=lambda tag: f"{tag}@sha256:{'0' * 64}", user=user)
    for _ in range(2):
        got = run(install(box, HostWorkspace(workspace, sandbox=box), env, tree))
        assert got.exit_code == 0, got.stdout_tail + got.stderr_tail
        assert in_cache(box) == ""
    ran = run(box.exec(["cat", "/tmp/ran"], network=NONE, timeout_s=30)).stdout_tail  # noqa: S108
    assert set(ran.split()) == {"plug"}


@one_python
def test_a_project_without_packages(
    box: DockerSandbox,  # noqa: F811
    workspace: Path,  # noqa: F811
    run: Runner,  # noqa: F811
) -> None:
    pyproject = b'[project]\nname = "x"\nrequires-python = ">=3.9"\n[tool.pdm]\n'
    files = blobs({**TESTS, "pyproject.toml": pyproject + b"distribution = false\n"})
    HostWorkspace(workspace).replace_tree(files)
    tree = BlobTree("0" * 40, files)
    env = detect_env(tree, image_ref=lambda tag: f"{tag}@sha256:{'0' * 64}")
    got = run(install(box, HostWorkspace(workspace, sandbox=box), env, tree))
    assert got.exit_code == 0, got.stdout_tail + got.stderr_tail
    assert (workspace / "pdm.lock").is_file()


@one_python
def test_a_lockfile_for_a_command_that_makes_none(
    box: DockerSandbox,  # noqa: F811
    workspace: Path,  # noqa: F811
    run: Runner,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    serving(monkeypatch, json.dumps(_SCRIPTS))
    unused = {path: data for path, data in REPO.items() if path.startswith("libs/unused/")}
    pyproject = b'[project]\nname = "x"\nversion = "1"\nrequires-python = ">=3.9"\n'
    pyproject += b'dependencies = ["unused @ file:///${PROJECT_ROOT}/libs/unused"]\n'
    pyproject += b"[tool.pdm]\ndistribution = false\n" + SOURCE
    files = blobs({**TESTS, **unused, "pyproject.toml": pyproject})
    HostWorkspace(workspace).replace_tree(files)
    # The lockfile alone makes no environment: where that goes is up to the command.
    cmd = "test ! -e .venv && test ! -e __pypackages__ && pdm install --frozen-lockfile"
    user = DetectOverrides(install_cmd=cmd)
    for update in (False, True):
        tree = BlobTree("0" * 40, files)
        env = detect_env(tree, image_ref=lambda tag: f"{tag}@sha256:{'0' * 64}", user=user)
        got = run(
            install(box, HostWorkspace(workspace, sandbox=box), env, tree, update_lock=update)
        )
        assert got.exit_code == 0, got.stdout_tail + got.stderr_tail
        data = (workspace / "pdm.lock").read_bytes()
        lock = tomllib.loads(data.decode())
        assert {each["name"]: each["version"] for each in lock["package"]} == {
            "dep": "1.0",
            "unused": "1.0",
        }
        files = {**files, **blobs({"pdm.lock": data})}
        run(box.exec(["rm", "-r", ".venv"], network=NONE, timeout_s=60)) if not update else None
    code = "import unused; print(unused.built)"
    said = run(box.exec([".venv/bin/python", "-c", code], network=NONE, timeout_s=30))
    assert said.stdout_tail.split() == ["True"], said


@one_python
@pytest.mark.parametrize("poetry", [False, True])
def test_settings_that_need_another_cache(
    box: DockerSandbox,  # noqa: F811
    workspace: Path,  # noqa: F811
    run: Runner,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    poetry: bool,
) -> None:
    """uv has its own, and `install.cache` makes links to PDM's, which is thrown away. (Once with
    the other lockfile, and once for a project that says all in Poetry's way.)"""
    serving(monkeypatch, json.dumps(_SCRIPTS))
    config = b"use_uv = true\n[install]\ncache = true\n"
    if poetry:
        pyproject = b'[tool.poetry]\nname = "x"\nversion = "1"\npackage-mode = false\n'
        pyproject += b'[tool.poetry.dependencies]\npython = ">=3.9"\ndep = "*"\n' + SOURCE
        files = blobs({"pdm.lock": b"", "pdm.toml": config})
    else:
        pyproject = b'[project]\nname = "x"\nrequires-python = ">=3.9"\ndependencies = ["dep"]\n'
        pyproject += b"[tool.pdm]\ndistribution = false\n" + SOURCE
        files = blobs({"pdm.toml": config + b'[lock]\nformat = "pylock"\n'})
    files |= blobs({**TESTS, "pyproject.toml": pyproject})
    HostWorkspace(workspace).replace_tree(files)
    tree = BlobTree("0" * 40, files)
    user = DetectOverrides(install_cmd="pdm lock && pdm sync")
    env = detect_env(tree, image_ref=lambda tag: f"{tag}@sha256:{'0' * 64}", user=user)
    got = run(install(box, HostWorkspace(workspace, sandbox=box), env, tree))
    assert got.exit_code == 0, got.stdout_tail + got.stderr_tail
    lock = workspace / ("pdm.lock" if poetry else "pylock.toml")
    assert b'name = "dep"' in lock.read_bytes()
    code = "import dep; print(dep.built)"
    said = run(box.exec([".venv/bin/python", "-c", code], network=NONE, timeout_s=30))
    assert said.stdout_tail.split() == ["False"], said
