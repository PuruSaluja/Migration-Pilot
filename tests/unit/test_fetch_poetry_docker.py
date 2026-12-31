"""P2-22d (SPEC §9.3): a Poetry install in which nobody else's code runs while the network is open.
The packages and the index are those of `test_fetch_uv_docker.py`: their build code, and that of
the tool they are built with, says when it runs."""

from __future__ import annotations

import base64
import io
import json
import tomllib
import zipfile
from collections.abc import Mapping
from pathlib import Path

import pytest
from docker_helpers import NONE, Runner, client, run, run_id  # noqa: F401
from test_fetch_docker import blobs, box, in_cache, workspace  # noqa: F401
from test_fetch_pip_docker import INDEX, PYPROJECT, RAN, metadata, sdist, source, wheel
from test_fetch_uv_docker import ASKS, OLD, SERVED
from test_install_docker import refs  # noqa: F401

from mpilot.detect.env import DetectOverrides, detect_env
from mpilot.sandbox.driver import DockerSandbox
from mpilot.sandbox.workspace import HostWorkspace
from mpilot.testing.infra_doubles import BlobTree
from mpilot.verify import fetch_poetry
from mpilot.verify.fetch import LOADER
from mpilot.verify.fetch_poetry import _PYTHON, _SCRIPTS
from mpilot.verify.install import install

pytestmark = pytest.mark.docker

some_pythons = pytest.mark.parametrize("box", ["python:3.9", "python:3.13"], indirect=True)

#: Here `asks` is built with setuptools, as it says, and that asks for `wheel` when it runs.
ASKS = {**ASKS, "PKG-INFO": metadata("asks", *OLD).encode()}
ASKS["pyproject.toml"] = PYPROJECT.replace(b'["buildtool"]', b'["buildtool", "setuptools"]')
SERVED = {
    **SERVED,
    "asks/asks-1.0.tar.gz": sdist("asks", ASKS),
    "rare/rare-1.0-py3-none-any.whl": wheel("rare"),
    "tool/tool-1.0-py3-none-any.whl": wheel("tool"),
    "poetry-core/poetry_core-1.0-py3-none-any.whl": wheel("poetry_core"),
    "setuptools/setuptools-1.0-py3-none-any.whl": wheel("setuptools"),
}
REPO = {
    "pyproject.toml": b"""[tool.poetry]
name = "project"
version = "1.0"
description = ""
authors = []
[tool.poetry.dependencies]
python = ">=3.9"
new = "1.0"
asks = "*"
member = { path = "libs/member", develop = true }
unused = { path = "libs/unused", optional = true }
[tool.poetry.group.dev.dependencies]
extra = "*"
[[tool.poetry.source]]
name = "here"
url = "http://127.0.0.1:8000/simple"
priority = "primary"
[tool.poetry.build]
script = "build.py"
[build-system]
requires = ["poetry-core", "tool"]
build-backend = "poetry.core.masonry.api"
""",
    "project.py": b"built = False\n",
    "build.py": b"import tool\nopen('project.py', 'w').write('built = True')\n",
    **{f"libs/member/{k}": v for k, v in source("member", "Requires-Dist: dep").items()},
    "libs/member/pyproject.toml": PYPROJECT
    + b'[project]\nname = "member"\ndynamic = ["version", "dependencies"]\n'
    + b"[tool.setuptools.dynamic]\ndependencies = {file = ['needs.txt']}\n",
    "libs/member/needs.txt": b"dep\n",
    # Not installed, but in the lockfile; and only its own build says which version it is.
    "libs/unused/backend.py": source("unused", "Requires-Dist: dep")["backend.py"],
    "libs/unused/pyproject.toml": PYPROJECT.replace(b'["buildtool"]', b'["buildtool", "rare"]')
    + b'[project]\nname = "unused"\ndynamic = ["version"]\ndependencies = ["dep"]\n',
    "pytest.ini": b"[pytest]\n",
    "tests/test_a.py": b"def test_a(): ...\n",
}


#: A plugin of Poetry, and a project that asks for it and for nothing else.
PLUGIN = {
    "plugged.py": "from poetry.plugins.application_plugin import ApplicationPlugin\n"
    f"{RAN}\nran('plug')\nclass Plugged(ApplicationPlugin):\n"
    "    def activate(self, application): pass\n",
    "plug-1.0.dist-info/entry_points.txt": "[poetry.application.plugin]\nx = plugged:Plugged\n",
}
PLUGGED = {
    "pyproject.toml": b"""[tool.poetry]
package-mode = false
[tool.poetry.dependencies]
python = ">=3.9"
[tool.poetry.requires-plugins]
plug = "*"
[[tool.poetry.source]]
name = "here"
url = "http://127.0.0.1:8000/simple"
priority = "primary"
""",
    "pytest.ini": b"[pytest]\n",
    "tests/test_a.py": b"def test_a(): ...\n",
}


def serving(
    monkeypatch: pytest.MonkeyPatch, scripts: str, packages: Mapping[str, bytes] = SERVED
) -> None:
    served = json.dumps({path: base64.b64encode(data).decode() for path, data in packages.items()})
    # An hour can go by before the install: what Poetry itself remembers is too old by then.
    index = INDEX.replace("max-age=600", "max-age=0")
    command = (_PYTHON, "-I", "-c", f"{index}\n{LOADER}", served, scripts)
    monkeypatch.setattr(fetch_poetry, "_POETRY", command)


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
        locks.append((workspace / "poetry.lock").read_bytes())
        files = {**files, **blobs({"poetry.lock": locks[-1]})}
        run(box.exec(["rm", "-r", ".venv"], network=NONE, timeout_s=60)) if not update else None

    # `poetry lock` runs again in the install, and only that can know the version of `member`.
    assert [each.replace(b'"9999"', b'"1.0"') for each in fetched] == [locks[0], locks[2]]
    assert locks[0] == locks[1] == locks[2]
    assert b"9999" not in locks[0]

    code = "import new, old, asks, dep, extra, member, project; "
    code += "print(new.built, old.built, asks.built, member.built, project.built)"
    said = run(box.exec([".venv/bin/python", "-c", code], network=NONE, timeout_s=30))
    assert said.stdout_tail.split() == ["True"] * 5, said
    ran = run(box.exec(["cat", "/tmp/ran"], network=NONE, timeout_s=30)).stdout_tail  # noqa: S108
    assert {"new", "old", "asks", "member", "p"} <= set(ran.split())
    left = run(box.exec(["sh", "-c", "ls -d /tmp/tmp.*"], network=NONE, timeout_s=30))
    assert left.exit_code != 0, left.stdout_tail  # the copy of the cache is gone


@pytest.mark.parametrize("box", ["python:3.13"], indirect=True)
@pytest.mark.parametrize("kernel", [False, True])
def test_plain_poetry_does_run_them(
    box: DockerSandbox,  # noqa: F811
    workspace: Path,  # noqa: F811
    run: Runner,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    kernel: bool,
) -> None:
    """The control for the test above: the same fetch with Poetry as it is. If the kernel refuses
    programs, that alone is enough for builds, which are programs."""
    [pip, answers, offline, (name, poetry)] = _SCRIPTS
    replace, refuse = "    replace_what_runs_code(env)\n", "    refuse_programs()\n"
    assert poetry.count(replace) == poetry.count(refuse) == 1
    poetry = poetry.replace(replace, "").replace(refuse, refuse if kernel else "")
    serving(monkeypatch, json.dumps([pip, answers, offline, (name, poetry)]))
    tree = BlobTree("0" * 40, blobs(REPO))
    HostWorkspace(workspace).replace_tree(tree.files)
    env = detect_env(tree, image_ref=lambda tag: f"{tag}@sha256:{'0' * 64}")
    got = run(install(box, HostWorkspace(workspace, sandbox=box), env, tree))
    assert got.exit_code != 0 or not kernel, got.stdout_tail
    ran = in_cache(box).split()
    assert not ran if kernel else {"new", "p"} <= set(ran), (ran, got)


@pytest.mark.parametrize("box", ["python:3.13"], indirect=True)
def test_plugins_run_only_without_the_network(
    box: DockerSandbox,  # noqa: F811
    workspace: Path,  # noqa: F811
    run: Runner,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    code = "from importlib.metadata import distributions as d\n"
    code += "for x in d(): print(x.name, x.version)"
    said = run(box.exec([_PYTHON, "-I", "-c", code], network=NONE, timeout_s=30)).stdout_tail
    served = {"plug/plug-1.0-py3-none-any.whl": wheel("plug", more=PLUGIN)}
    # Poetry looks up all that it consists of, to install a plugin that fits.
    for name, version in map(str.split, said.splitlines()):
        plain = name.lower().replace("_", "-").replace(".", "-")
        data = f"Metadata-Version: 2.1\nName: {plain}\nVersion: {version}\n"
        file = f"{plain.replace('-', '_')}-{version}"
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w") as archive:
            archive.writestr(f"{file}.dist-info/METADATA", data)
        served[f"{plain}/{file}-py3-none-any.whl"] = out.getvalue()
    serving(monkeypatch, json.dumps(_SCRIPTS), served)
    files = blobs(PLUGGED)
    HostWorkspace(workspace).replace_tree(files)
    tree = BlobTree("0" * 40, files)
    env = detect_env(tree, image_ref=lambda tag: f"{tag}@sha256:{'0' * 64}")
    for _ in range(2):  # it is installed by the first one and loaded by the second
        got = run(install(box, HostWorkspace(workspace, sandbox=box), env, tree))
        assert got.exit_code == 0, got.stdout_tail + got.stderr_tail
        assert in_cache(box) == ""
    ran = run(box.exec(["cat", "/tmp/ran"], network=NONE, timeout_s=30)).stdout_tail  # noqa: S108
    assert set(ran.split()) == {"plug"}


@pytest.mark.parametrize("box", ["python:3.13"], indirect=True)
def test_a_project_without_packages(
    box: DockerSandbox,  # noqa: F811
    workspace: Path,  # noqa: F811
    run: Runner,  # noqa: F811
) -> None:
    pyproject = b'[tool.poetry]\npackage-mode = false\n[tool.poetry.dependencies]\npython = "*"\n'
    files = blobs({**PLUGGED, "pyproject.toml": pyproject})
    HostWorkspace(workspace).replace_tree(files)
    tree = BlobTree("0" * 40, files)
    env = detect_env(tree, image_ref=lambda tag: f"{tag}@sha256:{'0' * 64}")
    got = run(install(box, HostWorkspace(workspace, sandbox=box), env, tree))
    assert got.exit_code == 0, got.stdout_tail + got.stderr_tail
    assert (workspace / "poetry.lock").is_file()


@pytest.mark.parametrize("box", ["python:3.13"], indirect=True)
def test_a_lockfile_for_a_command_that_makes_none(
    box: DockerSandbox,  # noqa: F811
    workspace: Path,  # noqa: F811
    run: Runner,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    serving(monkeypatch, json.dumps(_SCRIPTS))
    unused = {path: data for path, data in REPO.items() if path.startswith("libs/unused/")}
    pyproject = PLUGGED["pyproject.toml"].replace(
        b'[tool.poetry.requires-plugins]\nplug = "*"\n', b"unused = {path = 'libs/unused'}\n"
    )
    files = blobs({**PLUGGED, **unused, "pyproject.toml": pyproject})
    HostWorkspace(workspace).replace_tree(files)
    tree = BlobTree("0" * 40, files)
    user = DetectOverrides(install_cmd="poetry install")
    env = detect_env(tree, image_ref=lambda tag: f"{tag}@sha256:{'0' * 64}", user=user)
    got = run(install(box, HostWorkspace(workspace, sandbox=box), env, tree))
    assert got.exit_code == 0, got.stdout_tail + got.stderr_tail
    lock = tomllib.loads((workspace / "poetry.lock").read_text())
    assert {each["name"]: each["version"] for each in lock["package"]} == {
        "dep": "1.0",
        "unused": "1.0",
    }
    # The lockfile alone makes no environment: where that goes is up to the command.
    assert got.stderr_tail.count("Creating virtualenv") == 1, got.stderr_tail
    assert "Creating virtualenv" in got.stderr_tail.partition("Skipping virtualenv creation")[2]
    code = "import unused; print(unused.built)"
    said = run(box.exec([".venv/bin/python", "-c", code], network=NONE, timeout_s=30))
    assert said.stdout_tail.split() == ["True"], said
