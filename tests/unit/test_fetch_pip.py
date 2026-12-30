"""P2-22c (SPEC §9.3): the plan for the fetch of pip, and what is read from a project without
running it. What pip then does is `test_fetch_pip_docker.py`."""

from __future__ import annotations

import ast
import asyncio
import hashlib
import io
import json
import platform
import subprocess
import sys
import tarfile
import time
import zipfile
from collections.abc import Mapping
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from packaging.requirements import Requirement

from mpilot.core.types import NetworkMode
from mpilot.detect.env import DetectOverrides, detect_env
from mpilot.models.artifacts import FileBlob
from mpilot.sandbox.base import ExecResult
from mpilot.testing.infra_doubles import BlobTree, FakeSandbox, MemoryWorkspace
from mpilot.verify import pip_fetch
from mpilot.verify.fetch import FetchPlan
from mpilot.verify.fetch_python import _SCRIPT, PYPI_HOSTS, _read_command, plan_python_fetch
from mpilot.verify.install import install
from mpilot.verify.python_metadata import Project, read_project

TESTS = {"pytest.ini": b"[pytest]\n", "tests/test_a.py": b"def test_a(): ...\n"}


def tree_of(files: Mapping[str, bytes]) -> BlobTree:
    return BlobTree("0" * 40, {k: FileBlob(mode="100644", data=v) for k, v in files.items()})


def planned(files: Mapping[str, bytes], cmd: str | None = None) -> FetchPlan:
    tree = tree_of({**TESTS, **files})
    user = DetectOverrides(install_cmd=cmd)
    env = detect_env(tree, image_ref=lambda tag: f"{tag}@sha256:{'0' * 64}", user=user)
    plan = plan_python_fetch(env, tree, env.profile.install_cmd)
    assert plan is not None
    return plan


def spec_of(plan: FetchPlan) -> dict[str, Any]:
    spec = json.loads(plan.argv[-1])
    assert isinstance(spec, dict)
    return spec


# --- the plan ------------------------------------------------------------------------------------


def test_the_fetch_and_the_install_use_the_same_list() -> None:
    plan = planned({"requirements.txt": b"six\n"})
    assert plan.argv[:4] == ("/usr/local/bin/python", "-I", "-c", _SCRIPT)
    spec = spec_of(plan)
    assert spec["requests"] == [["-r", "requirements.txt", "--"]]
    assert spec["builds"] == []
    assert plan.before.startswith("export PIP_NO_INDEX=true ")
    assert f"PIP_FIND_LINKS={spec['store']}/{spec['list']} " in plan.before
    assert plan.hosts == PYPI_HOSTS
    assert plan.take == plan.notes == ()
    again = planned({"requirements.txt": b"six\n"})
    assert spec_of(again)["list"] != spec["list"]  # another run's list is never read


def test_the_install_runs_without_a_network() -> None:
    tree = tree_of({**TESTS, "requirements.txt": b"six\n"})
    env = detect_env(tree, image_ref=lambda tag: f"{tag}@sha256:{'0' * 64}")
    ok = ExecResult(exit_code=0, stdout_tail="", stderr_tail="", duration_s=1, truncated=False)
    box = FakeSandbox(result=ok)
    asyncio.run(install(box, MemoryWorkspace(dict(tree.files), sandbox=box), env, tree))
    [((_, _, command), network)] = box.execs
    assert command.endswith("; python -m venv .venv && .venv/bin/pip install -r requirements.txt")
    assert network is NetworkMode.NONE
    assert len(box.fetches) == 1


def test_the_clean_copy_has_no_code() -> None:
    files = {
        "requirements.txt": b"-r reqs/base.txt\n-e ./libs/a[x]\n./libs/b # why\n",
        "reqs/base.txt": b"-c c.txt\n--requirement=../more.txt\nsix\n",
        "reqs/c.txt": b"six<2\n",
        "more.txt": b"-r requirements.txt\n-r ../outside.txt\n",
        "reqs/unused.txt": b"x\n",
        "setup.py": b"from setuptools import setup\nsetup(name='root', setup_requires=['cffi'])\n",
        "libs/a/pyproject.toml": b"[build-system]\nrequires = ['hatchling']\n",
        "libs/a/a.py": b"secret",
        "libs/b/setup.py": b"setup(install_requires=f())",
        "tests/sample/setup.py": b"setup(install_requires=f())",
        "vendor/x-1.0-py3-none-any.whl": b"\0",
        "vendor/y-1.0.tar.gz": b"\0",
        "node_modules/z/z.whl": b"\0",
        "app.py": b"secret",
    }
    plan = planned(files)
    assert plan.files.keys() == {
        *("requirements.txt", "reqs/base.txt", "reqs/c.txt", "more.txt"),
        *("setup.py", "PKG-INFO", "libs/a/pyproject.toml", "libs/a/PKG-INFO"),
        *("libs/b/setup.py", "libs/b/PKG-INFO"),
        *("vendor/x-1.0-py3-none-any.whl", "vendor/y-1.0.tar.gz"),
    }
    assert plan.files["setup.py"].data == plan.files["libs/b/setup.py"].data == b""
    assert b"Name: root\n" in plan.files["PKG-INFO"].data
    assert spec_of(plan)["builds"] == [["cffi"]]
    unread = "could not be read without running it"
    assert set(plan.notes) == {  # nothing about tests/sample, which nobody installs
        f"libs/a: {unread}: no dependencies in `[project]` of pyproject.toml",
        f"libs/b: {unread}: `install_requires` in setup.py",
    }


def test_requirement_files_are_copied_as_they_are() -> None:
    """PowerShell writes UTF-16, and one with hashes can be too large for `read_text`."""
    windows = "-e ./a\r\n-r more.txt\r\n".encode("utf-16")
    more = b"six \\\n  --hash=sha256:0\n" * 60_000 + b"-e ./b\n"
    assert len(more) > 1 << 20
    files = {"requirements.txt": windows, "more.txt": more, "a/setup.py": b"setup()"}
    plan = planned({**files, "b/setup.py": b"setup()"})
    assert plan.files["requirements.txt"].data == windows
    assert plan.files["more.txt"].data == more
    assert {"a/PKG-INFO", "b/PKG-INFO"} <= plan.files.keys()
    assert plan.notes == ()


@pytest.mark.parametrize(
    ("line", "installed"),
    [
        *((line, True) for line in ("./a", "a/", "-e ./a", "--editable=a", "-e a[x,y]  # why")),
        *((line, True) for line in ("-e file:./a", "p @ file:./a", "p[x]@file:a ; x", "file:%61")),
        *((line, True) for line in ("file:./a#egg=p", "./a ;python_version>'3'")),
        *((line, False) for line in ("# ./a", "a==1", "https://e.com/a", "../a", "", "  # x")),
    ],
)
def test_lines_that_install_a_project_of_the_repository(line: str, installed: bool) -> None:
    files = {"pyproject.toml": b"[project]\nname='root'\n", "a/setup.py": b"setup()"}
    files["requirements.txt"] = line.encode() + b"\n"
    plan = planned(files, cmd="pip install -r requirements.txt")
    assert ("a/PKG-INFO" in plan.files) is installed
    assert "PKG-INFO" not in plan.files  # the root is not installed


def test_what_is_not_read_is_said() -> None:
    link = FileBlob(mode="120000", data=b"other.txt")
    tree = BlobTree("0" * 40, {**tree_of(TESTS).files, "requirements.txt": link})
    env = detect_env(tree, image_ref=lambda tag: f"{tag}@sha256:{'0' * 64}")
    plan = plan_python_fetch(env, tree, "pip install -r requirements.txt")
    assert plan is not None
    assert plan.notes == ("requirements.txt: not read, it is a link or too large",)

    many = {f"r{n}.txt": f"-r r{n + 1}.txt\n".encode() for n in range(200)}
    plan = planned({**many, "requirements.txt": b"-r r0.txt\n"})
    assert len(plan.files) == 100
    assert plan.notes == ("not all requirements files were read, there are too many",)

    projects = {f"p{n}/setup.py": b"setup()" for n in range(101)}
    lines = "".join(f"-e ./p{n}\n" for n in range(101)).encode()
    plan = planned({**projects, "requirements.txt": lines})
    assert plan.notes == ("p100: not read, too many projects are installed",)

    needs = [f"p @ https://e.com/{'x' * 900}{n}" for n in range(10)]
    projects = {
        f"p{n}/setup.py": f"setup(setup_requires={[*needs, str(n)]})".encode() for n in range(9)
    }
    plan = planned({**projects, "requirements.txt": lines})
    assert plan.notes[-1] == "`setup_requires` is too long, not all of it was fetched"
    assert len(plan.argv[-1]) < 100_000  # Linux allows 128 KiB
    assert len(spec_of(plan)["builds"]) == 6


def test_packages_from_git_are_named() -> None:
    plan = planned(
        {
            "requirements.txt": (
                b"a @ git+https://e.com/a\n-e git+ssh://git@e.com/b.git@v1#egg=b\n"
                b"git+https://e.com/c\n# git+https://e.com/no\nd[x] @ git+https://e.com/d ; x\n"
            ),
            "pyproject.toml": b"[project]\nname='r'\ndependencies=['e @ git+https://e.com/e']",
        }
    )
    assert sorted(plan.from_git()) == ["a", "b", "d", "e", "git+https://e.com/c"]


def test_other_tools_have_no_fetch_yet() -> None:
    pyproject = b"[project]\nname='r'\nversion='1'\n"
    for lock in ("uv.lock", "pdm.lock", "poetry.lock"):
        tree = tree_of({**TESTS, "pyproject.toml": pyproject, lock: b""})
        env = detect_env(tree, image_ref=lambda tag: f"{tag}@sha256:{'0' * 64}")
        assert plan_python_fetch(env, tree, env.profile.install_cmd) is None, lock


@pytest.mark.parametrize(
    ("cmd", "expected"),
    [
        ("pip install -r a.txt", [["-r", "a.txt", "--"]]),
        (
            "python3.12 -m venv .venv && .venv/bin/pip install -U pip && "
            ".venv/bin/python -m pip install -q -c c.txt --pre -e '.[dev,test]' 'six>=1,<2'",
            [["--", "pip"], ["-c", "c.txt", "--pre", "--", ".[dev,test]", "six>=1,<2"]],
        ),
        (
            "pip install --no-binary lxml --only-binary=:all: x",
            [["--no-binary=lxml", "--only-binary=:all:", "--", "x"]],
        ),
        ("pip install", None),
        ("pip install -U", None),
        ("pip install -r", None),
        ("pip install -c c.txt", None),
        ("pip install --target x y", None),
        ("pip install --config-settings=a=b y", None),
        ("pip download x", None),
        ("python setup.py develop", None),
        ("python -m venv .venv", None),
        ("pip install x; make", None),
        ("pip install x && make", None),
        ("pip install git+https://e.com/x", None),
        ("cd web && pip install x", None),
        ("pip install 'x", None),
        ("", None),
    ],
)
def test_what_an_install_command_asks_for(cmd: str, expected: list[list[str]] | None) -> None:
    assert _read_command(cmd) == expected


def test_a_command_that_is_not_understood_fetches_for_the_detected_one() -> None:
    plan = planned({"requirements.txt": b"six\n"}, cmd="make install")
    assert spec_of(plan)["requests"] == [["-r", "requirements.txt", "--"]]
    assert plan.notes == ("install_cmd is not a plain pip install: fetched for the detected one",)


# --- a project's dependencies --------------------------------------------------------------------


def project(files: Mapping[str, str], folder: str = "") -> Project:
    return read_project(tree_of({k: v.encode() for k, v in files.items()}), folder)


SETUP_PY = """
import os
from setuptools import find_packages, setup
BASE = ["a>=1", 'b; python_version < "3"']
DEV: list[str] = BASE + ["c"]
setup(
    name="demo", version=os.environ["V"], packages=find_packages(),
    install_requires=BASE,
    extras_require={"dev": DEV, ":os_name == 'nt'": ["d"], "x:os_name == 'nt'": ("e",)},
    setup_requires="f",
)
"""


def test_setup_py_is_read_and_not_run() -> None:
    found = project({"setup.py": SETUP_PY})
    assert (found.name, found.version, found.unread) == ("demo", "9999", [])
    assert found.build_requires == ["f"]
    lines = found.pkg_info().decode().splitlines()
    assert lines[1:3] == ["Name: demo", "Version: 9999"]
    assert [line for line in lines if line.startswith("Provides")] == [
        "Provides-Extra: dev",
        "Provides-Extra: x",
    ]
    wanted = {str(Requirement(line[15:])) for line in lines if line.startswith("Requires-Dist: ")}
    assert wanted == {
        "a>=1",
        'b; python_version < "3"',
        'a>=1; extra == "dev"',
        'b; python_version < "3" and extra == "dev"',
        'c; extra == "dev"',
        'd; os_name == "nt"',
        'e; os_name == "nt" and extra == "x"',
    }


@pytest.mark.parametrize(
    ("code", "unread"),
    [
        (
            "setup(install_requires=open('r.txt').read().split())",
            ["`install_requires` in setup.py"],
        ),
        ("setup(extras_require={**X})", ["`extras_require` in setup.py"]),
        ("setuptools.setup(**config)", ["`**` in setup.py"]),
        (
            "setup(install_requires=['not a requirement!'])",
            ["'not a requirement!' in install_requires"],
        ),
        ("def f(:", ["`everything` in setup.py"]),
        ("(" * 5000, ["`everything` in setup.py"]),
        ("import setuptools", ["`everything` in setup.py"]),
        ("setup()", []),
        ("setup(version=f(), name=g())", []),
    ],
)
def test_what_only_running_setup_py_can_tell_is_said(code: str, unread: list[str]) -> None:
    found = project({"setup.py": code})
    assert (found.requires, found.unread) == ([], unread)


@pytest.mark.parametrize(
    "change",
    [
        *("X += ['b']", "X.append('b')", "if x: X = ['b']", "X[0] = 'b'", "del X[0]", "f(X)"),
        *("f(x=X)", "Y = X\nY.append('b')", "for X in Z: ..."),
    ],
)
def test_a_list_that_may_be_changed_is_used_and_said(change: str) -> None:
    code = f"X = ['a']\n{change}\nALL = X + ['c']\nsetup(install_requires=ALL)"
    found = project({"setup.py": code})
    assert (found.requires, found.unread) == (["a", "c"], ["`install_requires` in setup.py"])
    code = "X = ['a']\nZ = ['z']\nZ.append('y')\nsetup(install_requires=X, name='n')"
    assert project({"setup.py": code}).unread == []


def test_setup_cfg_is_read_as_setuptools_does() -> None:
    more = "[flake8]\nmax-line-length: 100\n"
    cfg = "[metadata]\nname: demo\n[options]\ninstall_requires: six\n"
    found = project({"setup.py": "setup()", "setup.cfg": more + cfg})
    assert (found.name, found.requires, found.unread) == ("demo", ["six"], [])
    for broken in ("no section\n", cfg + "[x]\ny=" + "z" * 3000, cfg + "# x\n" * 40_000):
        found = project({"setup.py": "setup()", "setup.cfg": broken})
        assert (found.requires, found.unread) == ([], ["setup.cfg"])


@pytest.mark.parametrize(
    ("text", "unread"),
    [
        ("[tool.poetry.dependencies]\nsix = '^1'\n", 1),
        ("[tool.flit.metadata]\nrequires = ['six']\n", 1),
        ("[build-system]\nrequires = ['setuptools']\n", 1),
        ("[project]\nname = 'x'\n[tool.poetry]\nx = 1\n", 0),
    ],
)
def test_other_ways_to_say_the_dependencies_are_named(text: str, unread: int) -> None:
    assert len(project({"pyproject.toml": text}).unread) == unread
    more = 0 if "build-system" in text else unread  # that is what setup.py is for
    assert len(project({"pyproject.toml": text, "setup.py": "setup()"}).unread) == more


DYNAMIC = "[project]\nname = 'x'\ndynamic = ['dependencies']\n[tool.setuptools.dynamic]\n"


@pytest.mark.parametrize(
    ("files", "requires"),
    [
        # doubles with every line
        ({"setup.py": "X=['six']\n" + "X=X+X\n" * 14 + "setup(install_requires=X)"}, 0),
        # many sums, each of them small
        (
            {
                "setup.py": f"X={['a'] * 3000}\n"
                + "".join(f"Y{n}=X+X\n" for n in range(4))
                + "setup(install_requires=Y3)"
            },
            0,
        ),
        # more time with every character of a line
        ({"setup.py": "setup()", "setup.cfg": "[a]\nb" + "\x0b" * 60_000 + "c\n"}, 0),
        ({"setup.py": f"setup(install_requires={'+'.join(['[1]'] * 1500)})"}, 0),
        ({"setup.py": "setup(install_requires=['a'])" + "#" * 200_000}, 0),
        ({"setup.py": r"setup(extras_require={':\ud800': ['a'], ':x y': ['a']})"}, 0),
        ({"setup.py": r"""setup(extras_require={'x:os_name=="\ud800"': ['a']})"""}, 0),
        ({"setup.py": r"setup(install_requires=['a @ https://e.com/\ud800', 'b'])"}, 1),
        ({"setup.py": f"setup(install_requires=['a;{'(' * 900}', 'a @ h:{'b' * 1000}', 'b'])"}, 1),
        # one file, named 2000 times; and too many files
        (
            {
                "pyproject.toml": DYNAMIC + f"dependencies = {{file = {['r.txt'] * 2000}}}",
                "r.txt": "six\n" * 50_000,
            },
            9893,
        ),
        (
            {
                "pyproject.toml": DYNAMIC
                + f"dependencies = {{file = {[f'{n}.txt' for n in range(60)]}}}",
                **{f"{n}.txt": "six\n" for n in range(60)},
            },
            50,
        ),
    ],
)
def test_a_project_costs_little_to_read(files: Mapping[str, str], requires: int) -> None:
    started = time.monotonic()
    found = project(files)
    assert (len(found.requires), found.extras) == (requires, {})
    assert found.unread
    assert len(found.pkg_info()) < 1 << 20
    assert time.monotonic() - started < 10


@pytest.mark.parametrize(
    ("text", "small"),
    [
        ("#" * 500_000, True),
        ("#" * 600_000, False),
        (f"[a{'.a' * 100}]\nb = 1", True),
        (f"  [a{'.a' * 101}]\nb = 1", False),  # every key below it costs as much
        (f"[a{'.a' * 50_000}]\n" + "b = 1\nc = 1\n" * 10_000, False),
        (f"x = {['a.b'] * 3000}", True),
        (f"x = {{a{'.a' * 50_000} = 1}}", False),
        ("".join(f"k{n}{'.a' * 2000} = 1\n" for n in range(9)), False),
    ],
)
def test_a_pyproject_costs_little_to_read(text: str, small: bool) -> None:
    started = time.monotonic()
    found = project({"pyproject.toml": text})
    assert ("pyproject.toml, it is too large or not UTF-8" not in found.unread) is small
    assert time.monotonic() - started < 10


def test_long_lines_cost_little_to_read() -> None:
    """Each took minutes: the time grew with the square of the length."""
    lines = [b"x" + b" " * 1_000_000 + b"y", b"a" * 1_000_000, b"-e" + b" " * 1_900 + b"@"]
    started = time.monotonic()
    plan = planned({"requirements.txt": b"\n".join(lines) + b"\n" * 2_000_000})
    assert [*plan.from_git()] == []
    assert time.monotonic() - started < 10


def test_setup_cfg() -> None:
    cfg = """
[metadata]
name = demo
version = attr: demo.__version__
[options]
install_requires =
    a>=1  # why
    # a comment
    b
setup_requires = c; d
[options.extras_require]
dev = e; f
docs = file: docs.txt
"""
    found = project({"lib/setup.cfg": cfg, "lib/setup.py": "setup()", "lib/docs.txt": "g\n"}, "lib")
    assert (found.name, found.version) == ("demo", "9999")
    assert found.requires == ["a>=1", "b"]
    assert found.extras == {"dev": ["e", "f"], "docs": ["g"]}
    assert found.build_requires == ["c", "d"]


def test_pyproject() -> None:
    text = """
[project]
name = "demo"
version = "1.2"
dependencies = ["a"]
[project.optional-dependencies]
dev = ["demo[x]"]
x = ["b"]
"""
    code = "setup(install_requires=['ignored'], extras_require=f())"
    found = project({"pyproject.toml": text, "setup.py": code})
    assert (found.name, found.version, found.requires) == ("demo", "1.2", ["a"])
    assert (found.extras, found.unread) == ({"dev": ["demo[x]"], "x": ["b"]}, [])


def test_dynamic_dependencies() -> None:
    head = '[project]\nname = "demo"\ndynamic = ["dependencies", "optional-dependencies"]\n'
    files = {"r.txt": "a # x\n-r other.txt\n\nb\n", "dev.txt": "c\n"}
    more = (
        '[tool.setuptools.dynamic]\ndependencies = {file = ["r.txt"]}\n'
        'optional-dependencies = {dev = {file = "dev.txt"}}\n'
    )
    found = project({**files, "pyproject.toml": head + more})
    assert (found.requires, found.extras, found.unread) == (["a", "b"], {"dev": ["c"]}, [])

    found = project({"pyproject.toml": head, "setup.py": "setup(install_requires=['d'])"})
    assert (found.requires, len(found.unread)) == (["d"], 1)
    found = project({"pyproject.toml": head})
    assert (found.requires, len(found.unread)) == ([], 2)


def test_a_project_cannot_add_lines_to_its_metadata() -> None:
    text = '[project]\nname = "a\\nRequires-Dist: x"\nversion = "1\\nName: y"\n'
    found = project({"lib/pyproject.toml": text}, "lib")
    assert found.pkg_info() == b"Metadata-Version: 2.1\nName: lib\nVersion: 9999\n"
    code = r"setup(extras_require={'a\nRequires-Dist: x': ['b'], 'c:\nName: z': ['d']})"
    assert project({"setup.py": code}).pkg_info().count(b"\n") == 3
    code = r"setup(install_requires=['a @ https://e.com/a\n\nbody', 'b'])"
    lines = project({"setup.py": code}).pkg_info().splitlines()
    assert lines[3:] == [b"Requires-Dist: a @ https://e.com/a body", b"Requires-Dist: b"]


@pytest.mark.parametrize("text", ["[", "x = " + "[" * 5000, "project = 3", "[project]\nname = 3"])
def test_an_unusable_pyproject_is_pips_to_report(text: str) -> None:
    assert project({"pyproject.toml": text}).name == "project"


# --- the script that runs in the container -------------------------------------------------------


def test_the_script_is_for_python_3_9() -> None:
    ast.parse(_SCRIPT, feature_version=(3, 9))
    assert "\nfrom mpilot" not in _SCRIPT


def published(tmp_path: Path, files: Mapping[str, str]) -> str:
    for name, text in files.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    folder = pip_fetch.published_metadata(tmp_path, "my pkg", "1.0")
    assert folder.name.endswith(".dist-info")
    return folder.name + "\n" + (folder / "METADATA").read_text()


def test_the_metadata_a_package_was_published_with(tmp_path: Path) -> None:
    info = (
        "Metadata-Version: 2.4\nName: a.b\nVersion: 2.0\nRequires-Python: >=3.8\n"
        "Provides-Extra: x\nRequires-Dist: c>=1\n  ,<2\nRequires-Dist: d; extra == 'x'\n"
        "\nRequires-Dist: body\n"
    )
    found = published(tmp_path, {"PKG-INFO": info, "a.egg-info/requires.txt": "ignored\n"})
    assert found == (
        "a.b-2.0.dist-info\nMetadata-Version: 2.1\nName: a.b\nVersion: 2.0\n"
        "Requires-Python: >=3.8\n"
        "Provides-Extra: x\nRequires-Dist: c>=1 ,<2\nRequires-Dist: d; extra == 'x'\n"
    )


def test_a_comment_that_is_not_utf_8_does_not_matter(tmp_path: Path) -> None:
    (tmp_path / "p.egg-info").mkdir()
    (tmp_path / "p.egg-info/requires.txt").write_bytes(b"a>=1\n[d\xe9v]\nb\n")
    assert "Requires-Dist: a>=1\n" in published(tmp_path, {})


def test_older_packages_say_it_in_another_file(tmp_path: Path) -> None:
    requires = "a>=1\n\n[dev]\nb\n\n[:os_name == 'nt']\nc\n"
    found = published(tmp_path, {"src/p.egg-info/requires.txt": requires}).splitlines()
    assert found[:4] == [
        "my_pkg-1.0.dist-info",
        "Metadata-Version: 2.1",
        "Name: my pkg",
        "Version: 1.0",
    ]
    assert "Provides-Extra: dev" in found
    assert {str(Requirement(line[15:])) for line in found if line.startswith("Requires-Dist")} == {
        "a>=1",
        'b; extra == "dev"',
        'c; os_name == "nt"',
    }


def test_programs_are_refused_before_pip_is_loaded(monkeypatch: pytest.MonkeyPatch) -> None:
    done: list[str] = []

    def load(name: str) -> None:
        done.append(name)
        raise KeyboardInterrupt

    monkeypatch.setattr(pip_fetch, "refuse_programs", lambda: done.append("refused"))
    monkeypatch.setattr(pip_fetch, "importlib", SimpleNamespace(import_module=load))
    with pytest.raises(KeyboardInterrupt):
        pip_fetch.main({})
    # The function for archives is replaced before another module takes a copy of it.
    assert done == ["refused", "pip._internal.utils.unpacking"]


#: `execve` and `execveat` by their x32 numbers. Their pointers have 32 bits, so what they point to
#: must be below 4 GiB.
X32 = """
import ctypes, struct
libc = ctypes.CDLL(None)
libc.mmap.restype = ctypes.c_void_p
low = libc.mmap(None, 4096, 3, 0x62, -1, 0)
text = b"".join(word.ljust(64, bytes(1)) for word in (b"/bin/sh", b"-c", b"echo ran"))
ctypes.memmove(low, text, len(text))
ctypes.memmove(low + 1024, struct.pack("4I", low, low + 64, low + 128, 0), 16)
path, args = ctypes.c_long(low), ctypes.c_long(low + 1024)
for call in ((520, path, args, None), (545, -100, path, args, None, 0)):
    if os.fork() == 0:
        libc.syscall(0x40000000 + call[0], *call[1:])
        os._exit(0)
    os.wait()
"""


def test_the_kernel_refuses_the_x32_calls_too() -> None:
    """Here and not in the sandbox: gVisor does not have them, but runc does."""

    def ran(before: str) -> list[str]:
        code = f"{_SCRIPT.partition('if __name__')[0]}\n{before}\n{X32}"
        argv = [sys.executable, "-I", "-c", code]
        done = subprocess.run(argv, capture_output=True, timeout=60)  # noqa: S603
        assert done.returncode == 0, done.stderr
        return done.stdout.decode().split()

    if sys.platform != "linux" or platform.machine() != "x86_64" or not ran(""):
        pytest.skip("this kernel has no x32 calls")
    assert ran("") == ["ran", "ran"]
    assert ran("refuse_programs()") == []


def tar_of(path: Path, members: list[tuple[str, bytes, bytes | str]]) -> Path:
    with tarfile.open(path, "w:gz") as tar:
        for name, kind, what in members:
            info = tarfile.TarInfo(name)
            info.type = kind
            if isinstance(what, str):
                info.linkname = what
            else:
                info.size = len(what)
            tar.addfile(info, None if isinstance(what, str) else io.BytesIO(what))
    return path


def unpacked(archive: Path, into: Path) -> dict[str, bytes]:
    pip_fetch.unpack(str(archive), str(into), "application/x-gzip")
    return {str(p.relative_to(into)): p.read_bytes() for p in into.rglob("*") if p.is_file()}


PACKED = {
    "PKG-INFO": b"info",
    "pyproject.toml": b"toml",
    "src/p.egg-info/requires.txt": b"six",
    "p.egg-info/PKG-INFO": b"more",
}


def test_only_the_metadata_of_a_package_is_unpacked(tmp_path: Path) -> None:
    file, code = tarfile.REGTYPE, b"code"
    names = ("p.py", "tests/PKG-INFO", "a/b/p.egg-info/PKG-INFO", "p.egg-info/top_level.txt")
    files = [("p-1/" + name, file, data) for name, data in PACKED.items()]
    files += [("p-1/" + name, file, code) for name in names]
    archive = tar_of(tmp_path / "p-1.tar.gz", [*files, ("p-1/setup.py", file, code)])
    expected = {**PACKED, "setup.py": b""}
    assert unpacked(archive, tmp_path / "tar") == expected

    with zipfile.ZipFile(tmp_path / "p-1.zip", "w") as packed:
        packed.writestr("p-1/", b"")
        for name, _, data in [*files, ("p-1/setup.py", file, code)]:
            packed.writestr(name, data)
    assert unpacked(tmp_path / "p-1.zip", tmp_path / "zip") == expected

    flat = tar_of(tmp_path / "flat.tar.gz", [(name[4:], kind, data) for name, kind, data in files])
    assert unpacked(flat, tmp_path / "flat") == PACKED


def test_an_archive_writes_nowhere_else(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "PKG-INFO").write_bytes(b"kept")
    file, link, hard = tarfile.REGTYPE, tarfile.SYMTYPE, tarfile.LNKTYPE
    archive = tar_of(
        tmp_path / "p-1.tar.gz",
        [
            ("p-1/a.egg-info", link, str(outside)),
            ("p-1/a.egg-info/PKG-INFO", file, b"through a link"),
            ("p-1/PKG-INFO", link, str(outside / "PKG-INFO")),
            ("p-1/../x.egg-info/PKG-INFO", file, b"above"),
            ("p-1/pyproject.toml", file, b"toml"),
            ("p-1/setup.py", link, "other.py"),
            ("p-1/b.egg-info/requires.txt", hard, "p-1/pyproject.toml"),  # of the archive: fine
        ],
    )
    into = tmp_path / "in" / "to"
    assert unpacked(archive, into) == {
        "a.egg-info/PKG-INFO": b"through a link",
        "pyproject.toml": b"toml",
        "setup.py": b"",  # pip only looks whether there is one
        "b.egg-info/requires.txt": b"toml",
    }
    assert not any(path.is_symlink() for path in into.rglob("*"))
    assert [path.name for path in into.parent.iterdir()] == ["to"]
    assert (outside / "PKG-INFO").read_bytes() == b"kept"


def link_to(name: str, digest: str | None, scheme: str = "https") -> SimpleNamespace:
    kind = "sha256" if digest else None
    return SimpleNamespace(scheme=scheme, filename=name, hash_name=kind, hash=digest)


def test_a_kept_file_is_used_only_with_the_right_content(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pip_fetch, "files", {})
    store = tmp_path / "store"
    store.mkdir()
    file = tmp_path / "downloaded"
    file.write_bytes(b"content")
    digest = hashlib.sha256(b"content").hexdigest()
    req = SimpleNamespace(link=link_to("a b.whl", digest), local_file_path=str(file))
    pip = SimpleNamespace(download_dir=str(store))
    kept = store / digest / "a b.whl"

    assert pip_fetch.stored(req.link, str(store), None) is None
    pip_fetch.keep(pip, req)
    assert pip_fetch.files == {"a b.whl": f"file://{store}/{digest}/a%20b.whl#sha256={digest}"}
    assert pip_fetch.stored(req.link, str(store), None) == str(kept)
    checked: list[str] = []
    asked = SimpleNamespace(check_against_path=checked.append)  # `--hash` in the requirements
    assert pip_fetch.stored(req.link, str(store), asked) == str(kept)
    assert checked == [str(kept)]
    assert pip_fetch.stored(link_to("a b.whl", None), str(store), None) is None
    assert pip_fetch.stored(link_to("a b.whl", digest, "file"), str(store), None) is None

    kept.write_bytes(b"changed")
    assert pip_fetch.stored(req.link, str(store), None) is None  # so it is downloaded again
    pip_fetch.keep(pip, req)
    assert kept.read_bytes() == b"content"
    assert len([*store.rglob("*")]) == 2  # nothing is left over
    req.local_file_path = str(kept)  # what `stored` gave
    pip_fetch.keep(pip, req)
    assert kept.read_bytes() == b"content"

    req.link = link_to("a.whl", None, "file")
    pip_fetch.keep(pip, req)
    assert pip_fetch.files.keys() == {"a b.whl"}


@pytest.mark.parametrize("name", ["../../x.whl", "a/b", "..", ".", ""])
def test_a_file_is_kept_in_the_store(name: str) -> None:
    with pytest.raises(ValueError, match="not the name"):
        pip_fetch.place("/store", "0" * 64, name)
    with pytest.raises(ValueError, match="not the name"):
        pip_fetch.place("/store", f"../{name}", "x.whl")


@pytest.mark.parametrize(
    ("requires", "expected"),
    [
        (["hatchling>=1", "x"], [("hatchling>=1", "x"), ("editables",)]),
        (["setuptools"], [("setuptools",), ("wheel",)]),
        (None, [("setuptools", "wheel"), ("wheel",)]),  # no pyproject.toml
        (["flit_core"], [("flit_core",)]),
    ],
)
def test_what_a_source_package_needs_to_be_built(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    requires: list[str] | None,
    expected: list[tuple[str, ...]],
) -> None:
    monkeypatch.setattr(pip_fetch, "builds", {})
    monkeypatch.setattr(pip_fetch, "finders", [None])
    monkeypatch.setattr(pip_fetch, "index_options", lambda finder: ("--no-index",))
    called: list[str] = []
    req = SimpleNamespace(
        load_pyproject_toml=lambda: None,
        pyproject_requires=requires,
        unpacked_source_directory=str(tmp_path),
        link=SimpleNamespace(filename="my-pkg-1.5.tar.gz"),
        name=None,
        req=None,
        _set_requirement=lambda: called.append("named"),
        assert_source_matches_version=lambda: called.append("checked"),
    )
    pip_fetch.prepare(SimpleNamespace(req=req))
    assert [*pip_fetch.builds] == [(("--no-index",), needs) for needs in expected]
    assert Path(req.metadata_directory).name == "my_pkg-1.5.dist-info"
    assert called == ["named", "checked"]


def test_builds_get_the_index_settings_of_the_request() -> None:
    finder = SimpleNamespace(
        format_control=SimpleNamespace(no_binary={"b", "a"}, only_binary=set()),
        allow_all_prereleases=True,
        index_urls=["https://one", "https://two"],
        find_links=["vendor"],
        trusted_hosts=["h"],
        prefer_binary=True,
    )
    assert pip_fetch.index_options(finder) == (
        *("--no-binary=a,b", "--only-binary=:none:", "--pre", "--index-url=https://one"),
        *("--extra-index-url=https://two", "--find-links=vendor", "--trusted-host=h"),
        "--prefer-binary",
    )
    finder.index_urls = []
    finder.release_control = SimpleNamespace(get_ordered_args=lambda: [("all_releases", ":all:")])
    options = pip_fetch.index_options(finder)
    assert "--no-index" in options
    assert "--all-releases=:all:" in options
