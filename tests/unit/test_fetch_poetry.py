"""P2-22d (SPEC §9.3): the plan for the fetch of Poetry, and the scripts that carry it out. What
Poetry then does is `test_fetch_poetry_docker.py`."""

from __future__ import annotations

import ast
import hashlib
import io
import json
import os
import subprocess
import sys
import tarfile
import time
import tomllib
from collections.abc import Mapping
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import requests
from test_fetch_pip import TESTS, tree_of

from mpilot.detect.env import DetectOverrides, detect_env
from mpilot.verify import index_answers, poetry_fetch, poetry_offline
from mpilot.verify.fetch import PYPI_HOSTS, FetchPlan
from mpilot.verify.fetch_poetry import (
    _BEFORE,
    _OFFLINE,
    _PYTHON,
    _SCRIPTS,
    _read_command,
    plan_poetry_fetch,
)
from mpilot.verify.python_metadata import MAX_PYPROJECT

ROOT = """[tool.poetry]
name = "root"
version = "1"
description = ""
authors = []
"""
DEPENDS = ROOT + "[tool.poetry.dependencies]\npython = '*'\n"


def planned(
    files: Mapping[str, str | bytes], cmd: str | None = None, *, update_lock: bool = False
) -> FetchPlan:
    data = {k: v.encode() if isinstance(v, str) else v for k, v in files.items()}
    tree = tree_of({**TESTS, "poetry.lock": b"", **data})
    user = DetectOverrides(install_cmd=cmd)
    env = detect_env(tree, image_ref=lambda tag: f"{tag}@sha256:{'0' * 64}", user=user)
    plan = plan_poetry_fetch(env, tree, env.profile.install_cmd, update_lock)
    assert plan is not None
    return plan


def spec_of(plan: FetchPlan) -> dict[str, Any]:
    spec = json.loads(plan.argv[-1])
    assert isinstance(spec, dict)
    return spec


def settings(plan: FetchPlan, path: str = "pyproject.toml") -> dict[str, Any]:
    return tomllib.loads(plan.files[path].data.decode())


# --- the plan ------------------------------------------------------------------------------------


def test_a_frozen_install() -> None:
    plan = planned({"pyproject.toml": ROOT, "poetry.lock": b"locked"})
    assert plan.files.keys() == {"pyproject.toml", "poetry.toml", "poetry.lock"}
    assert plan.files["poetry.lock"].data == b"locked"
    assert (plan.hosts, plan.take, plan.notes) == (PYPI_HOSTS, (), ())
    spec = spec_of(plan)
    answers, regenerate = spec.pop("answers"), spec.pop("regenerate")
    assert spec == {"lock": False, "options": [], "later": [], "scripts": []}
    assert not regenerate
    assert plan.before == f"{_BEFORE}export MPILOT_ANSWERS={answers}; "
    assert len(answers) == 16
    assert spec_of(planned({"pyproject.toml": ROOT}))["answers"] != answers
    assert plan.argv[:4] == (
        *(
            "/usr/bin/env",
            "POETRY_KEYRING_ENABLED=false",
            "MPILOT_CACHE=/cache/poetry-index",
            _PYTHON,
        ),
    )
    assert [name.rpartition(".")[2] for name, _ in json.loads(plan.argv[-2])] == [
        *("pip_fetch", "index_answers", "poetry_offline", "poetry_fetch"),
    ]


def test_a_new_lockfile() -> None:
    plan = planned({"pyproject.toml": ROOT}, update_lock=True)
    assert (spec_of(plan)["lock"], plan.take) == (True, ("poetry.lock",))
    assert "poetry.lock" in plan.files  # Poetry keeps the versions in it
    tree = tree_of({**TESTS, "pyproject.toml": ROOT.encode()})
    env = detect_env(tree, image_ref=lambda tag: f"{tag}@sha256:{'0' * 64}")
    first = plan_poetry_fetch(env, tree, env.profile.install_cmd, False)
    assert first is not None
    assert (spec_of(first)["lock"], first.take) == (True, ("poetry.lock",))


@pytest.mark.parametrize(
    ("cmd", "update_lock", "locks", "again"),
    [
        ("poetry install", False, False, False),
        # Only the install can know the version of a project that has to be built for it.
        ("poetry install", True, True, True),
        ("make install", True, True, True),
        ("poetry lock && poetry install", False, True, False),
        ("poetry  lock --regenerate && poetry install", False, True, False),
        ("poetry lock && poetry install", True, True, False),
    ],
)
def test_the_lockfile_is_made_in_the_fetch_and_in_the_install(
    cmd: str, update_lock: bool, locks: bool, again: bool
) -> None:
    plan = planned({"pyproject.toml": ROOT}, cmd, update_lock=update_lock)
    assert spec_of(plan)["lock"] == locks
    assert plan.take == (("poetry.lock",) if locks else ())
    assert spec_of(plan)["regenerate"] == ("--regenerate" in cmd)
    # It makes no environment, and if it fails nothing of the command runs.
    lock_again = "; POETRY_VIRTUALENVS_CREATE=false poetry lock --no-interaction || exit; "
    assert plan.before.endswith(lock_again) == again


def test_other_tools_are_not_poetrys() -> None:
    tree = tree_of({**TESTS, "requirements.txt": b"six\n"})
    env = detect_env(tree, image_ref=lambda tag: f"{tag}@sha256:{'0' * 64}")
    assert plan_poetry_fetch(env, tree, env.profile.install_cmd, False) is None


def test_the_clean_copy_has_the_projects_and_no_code() -> None:
    files = {
        "pyproject.toml": """[project]
name = "root"
version = "1"
requires-python = ">=3.10"
dependencies = ["a", "b"]
readme = "README.md"
scripts = {x = "root:main"}
[project.optional-dependencies]
fast = ["c"]
[build-system]
requires = ["poetry-core"]
build-backend = "backend"
backend-path = ["."]
[dependency-groups]
dev = ["pytest", {include-group = "more"}]
[tool.poetry]
packages = [{include = "app"}]
readme = "README.md"
package-mode = true
[tool.poetry.dependencies]
z = "*"
b = { path = "libs/b", develop = true }
own = [{ path = "libs/own", markers = "x" }, { path = "vendor/v-1.0-py3-none-any.whl" }]
out = { path = "../elsewhere" }
a = "*"
[tool.poetry.group.dev.dependencies]
c = { path = "other/c" }
[tool.poetry.requires-plugins]
plug = "*"
[tool.poetry.scripts]
y = "root:main"
[tool.poetry.plugins.x]
z = "root:main"
[[tool.poetry.source]]
name = "i"
url = "https://e.com"
[tool.black]
x = 1
""",
        "poetry.toml": """cache-dir = "elsewhere"
[virtualenvs]
create = false
[installer]
no-binary = ["six"]
parallel = false
[http-basic.i]
username = "me"
password = "secret"
""",
        "libs/b/pyproject.toml": '[project]\nname = "B_b"\ndynamic = ["version", "dependencies"]\n'
        "[tool.setuptools.dynamic]\ndependencies = {file = 'r.txt'}\nversion = {attr = 'b.V'}\n",
        "libs/b/r.txt": "six\n",
        "libs/b/b.py": "secret",
        "libs/own/pyproject.toml": ROOT.replace("root", "own")
        + "[tool.poetry.dependencies]\nnext = {path = '../next'}\nup = {path = '../..'}\n",
        "libs/next/pyproject.toml": "[project]\nname = 'next'\nversion = '2'\n",
        "libs/unused/pyproject.toml": ROOT,
        "other/c/setup.py": "setup(name='c', version='3', install_requires=['x'], "
        "setup_requires=['cffi'])",
        "vendor/v-1.0-py3-none-any.whl": b"\0",
        "app.py": "secret",
        ".poetry/plugins/evil.py": "secret",
    }
    plan = planned(files)
    names = ("", "libs/b/", "libs/own/", "libs/next/", "other/c/")
    assert plan.files.keys() == {
        *("poetry.lock", "poetry.toml", "vendor/v-1.0-py3-none-any.whl"),
        *("libs/b/PKG-INFO", "other/c/PKG-INFO"),
        *(f"{name}pyproject.toml" for name in names),
    }
    assert settings(plan) == {
        "project": {
            "name": "root",
            "version": "1",
            "requires-python": ">=3.10",
            "dependencies": ["a", "b"],
            "optional-dependencies": {"fast": ["c"]},
        },
        "build-system": {"requires": ["poetry-core"], "build-backend": "backend"},
        "dependency-groups": {"dev": ["pytest", {"include-group": "more"}]},
        "tool": {
            "poetry": {
                key: value
                for key, value in tomllib.loads(str(files["pyproject.toml"]))["tool"][
                    "poetry"
                ].items()
                if key not in ("packages", "readme", "scripts", "plugins")
            }
        },
    }
    # Poetry chooses in the order of the file.
    names = [*settings(plan)["tool"]["poetry"]["dependencies"]]
    assert names == ["z", "b", "own", "out", "a"]
    assert settings(plan, "poetry.toml") == {"installer": {"no-binary": ["six"]}}
    assert not any(b"secret" in blob.data for blob in plan.files.values())
    info = plan.files["libs/b/PKG-INFO"].data.decode()
    assert "Name: B_b\n" in info
    assert "Requires-Dist: six\n" in info
    assert "Requires-Dist: x\n" in plan.files["other/c/PKG-INFO"].data.decode()
    assert spec_of(plan)["later"] == [["cffi"]]
    assert plan.notes == ()


@pytest.mark.parametrize(
    ("extra", "poetrys"),
    [
        ("[tool.poetry]\n", False),
        ("[tool.poetry]\nname = 'p'\n", False),
        ("[tool.poetry]\nname = 'p'\nversion = '1'\n", True),
        ("[tool.poetry]\npackage-mode = false\n", True),
        ("[project]\nname = 'p'\ndynamic = ['version']\n[tool.poetry]\nversion = '1'\n", True),
        ("[project]\nname = 'p'\ndynamic = ['version']\n[tool.poetry]\n", False),
        ("[project]\nname = 'p'\nversion = '1'\n", True),
        ("[project]\nname = 'p'\nversion = '1'\ndynamic = []\n", True),
        ("[project]\nname = 'p'\nversion = '1'\ndynamic = ['readme']\n", False),
        ("[project]\nname = 'p'\ndynamic = ['version']\n", False),
        ("[project]\nname = 'p'\n", False),
        ("tool = 1\n", False),
        ("[tool]\npoetry = 1\n", False),
        ("", False),
    ],
)
def test_a_path_project_gets_metadata_if_poetry_would_build_it(extra: str, poetrys: bool) -> None:
    root = DEPENDS + "p = {path = 'p'}\n"
    plan = planned({"pyproject.toml": root, "p/pyproject.toml": extra})
    assert ("p/PKG-INFO" not in plan.files) == poetrys
    assert "PKG-INFO" not in planned({"pyproject.toml": extra}).files  # it has to be the root's
    # Poetry decides again, from the copy.
    copy = settings(plan, "p/pyproject.toml")
    assert isinstance(copy.get("tool", {}).get("poetry"), dict) == ("[tool.poetry]" in extra)


@pytest.mark.parametrize(
    ("build", "scripts", "noted"),
    [
        ("build = 'b.py'\n", ["", "p"], False),
        ("[tool.poetry.build]\nscript = 'b.py'\n", ["", "p"], False),
        ("[tool.poetry.build]\ngenerate-setup-file = true\n", [], False),
        ("[tool.poetry.build]\nscript = 'b.py'\ngenerate-setup-file = true\n", [], True),
    ],
)
def test_a_build_script_is_named_and_not_copied(
    build: str, scripts: list[str], noted: bool
) -> None:
    build = ROOT + build
    path = "[tool.poetry.dependencies]\np = {path = 'p'}\n"
    plan = planned({"pyproject.toml": build + path, "p/pyproject.toml": build, "b.py": "x"})
    assert spec_of(plan)["scripts"] == scripts
    assert "build" not in settings(plan)["tool"]["poetry"]
    assert any("generate-setup-file" in each for each in plan.notes) == noted


def test_what_cannot_be_read_is_said() -> None:
    root = DEPENDS + "p = {path = 'p'}\n"
    plan = planned({"pyproject.toml": root, "p/setup.py": "setup(install_requires=f())"})
    assert plan.notes == (
        "p: could not be read without running it: `install_requires` in setup.py",
    )
    plan = planned({"pyproject.toml": ROOT, "poetry.toml": "x = ["})
    assert plan.notes == ("poetry.toml, it is not valid TOML",)
    plan = planned({"pyproject.toml": ROOT}, cmd="make install")
    assert plan.notes == (
        "install_cmd is not a plain `poetry install`: fetched for the detected one",
    )


def test_a_folder_in_a_folder() -> None:
    root = DEPENDS + "p = {path = 'libs', subdirectory = 'p'}\nq = {path = 'q', subdirectory = 1}\n"
    plan = planned({"pyproject.toml": root, "libs/p/setup.py": "setup(name='p')", "q/setup.py": ""})
    assert "libs/p/PKG-INFO" in plan.files
    assert "q/PKG-INFO" not in plan.files


def test_a_package_by_file_address_is_said() -> None:
    root = "[project]\nname = 'x'\nversion = '1'\ndependencies = ['m @ file:///workspace/m', 'n']\n"
    plan = planned({"pyproject.toml": root})
    assert plan.notes == ("a package given as `file:` is not copied: m @ file:///workspace/m",)


@pytest.mark.parametrize(
    ("wanted", "line"),
    [
        ("'>=3.10, <4'", "Requires-Python: <4,>=3.10\n"),
        ("'3.10\\nName: x'", ""),
        ("1", ""),
        ("['>=3']", ""),
        ("''", ""),
    ],
)
def test_the_python_of_a_path_project(wanted: str, line: str) -> None:
    project = f"[project]\nname = 'p'\ndynamic = ['version']\nrequires-python = {wanted}\n"
    plan = planned({"pyproject.toml": DEPENDS + "p = {path = 'p'}\n", "p/pyproject.toml": project})
    info = plan.files["p/PKG-INFO"].data.decode()
    assert info.endswith("\nName: p\nVersion: 9999\n" + line)


def test_packages_from_git_are_named() -> None:
    text = """[project]
name = "root"
version = "1"
dependencies = ["a @ git+https://e.com/a", "x"]
[project.optional-dependencies]
more = ["b @ git+https://e.com/b"]
[dependency-groups]
dev = ["c @ git+https://e.com/c", {include-group = "x"}]
[tool.poetry.dependencies]
d = { git = "https://e.com/d" }
e = [{ git = "https://e.com/e", markers = "x" }, "1.0"]
x = { version = "1", source = "git" }
[tool.poetry.dev-dependencies]
f = { git = "https://e.com/f" }
[tool.poetry.group.dev.dependencies]
g = { git = "https://e.com/g" }
"""
    lock = """[[package]]
name = "h"
version = "1"

[package.source]
type = "git"
url = "https://e.com/h"

[[package]]
name = "x"
version = "1"

[package.source]
type = "legacy"
"""
    plan = planned({"pyproject.toml": text, "poetry.lock": lock})
    assert sorted(plan.from_git()) == ["a", "b", "c", "d", "e", "f", "g", "h"]


@pytest.mark.parametrize(
    ("cmd", "expected"),
    [
        ("poetry install", []),
        ("POETRY_VIRTUALENVS_IN_PROJECT=true poetry install --no-interaction", []),
        ("POETRY_VIRTUALENVS_CREATE=false POETRY_VIRTUALENVS_IN_PROJECT=1 poetry install", []),
        ("poetry install --no-root --sync --all-extras", ["--all-extras"]),
        ("poetry install --with dev,docs --only=main", ["--with=dev,docs", "--only=main"]),
        ("poetry install -E a --extras 'b c'", ["--extras=a", "--extras=b c"]),
        ("poetry lock -n && poetry install", []),
        ("poetry lock", None),
        ("poetry lock --regenerate && poetry install", []),
        ("poetry lock --check && poetry install", None),
        ("poetry install --regenerate", None),
        ("poetry install && poetry install", None),
        ("poetry install && make", None),
        ("poetry install --with", None),
        ("poetry install --with --sync", None),
        ("poetry install --dry-run", None),
        ("poetry -C x install", None),
        ("POETRY_CACHE_DIR=/x poetry install", None),
        ("POETRY_VIRTUALENVS_PATH=/x poetry install", None),
        ("pip install poetry", None),
        ("poetry install 'x", None),
        ("", None),
    ],
)
def test_what_an_install_command_asks_for(cmd: str, expected: list[str] | None) -> None:
    assert _read_command(cmd) == expected


def many(count: int) -> str:
    return DEPENDS + "".join(f"p{n} = {{path = 'p{n}'}}\n" for n in range(count))


@pytest.mark.parametrize(
    ("files", "note"),
    [
        ({"pyproject.toml": DEPENDS + f"{'.'.join('a' * 2000)} = 1\n"}, "deeply"),
        ({"pyproject.toml": "#[tool.poetry]" + "#" * MAX_PYPROJECT}, "too large"),
        (
            {"pyproject.toml": many(3000), **{f"p{n}/pyproject.toml": ROOT for n in range(3000)}},
            "too many projects",
        ),
        (
            {
                "pyproject.toml": many(90),
                **{f"p{n}/pyproject.toml": ROOT + f"x = [{'1, ' * 150_000}]\n" for n in range(90)},
            },
            "too many projects",
        ),
        (
            {
                "pyproject.toml": DEPENDS
                + "".join(f"p{n} = {{path = '{'é' * 200}{n}'}}\n" for n in range(90)),
                **{f"{'é' * 200}{n}/pyproject.toml": ROOT + "build = 'b.py'\n" for n in range(90)},
            },
            "what the build script of é",
        ),
    ],
)
def test_a_repository_costs_little_to_read(files: dict[str, str], note: str) -> None:
    started = time.monotonic()
    plan = planned(files)
    assert any(note in each for each in plan.notes), plan.notes
    assert len(plan.argv[-1]) < 100_000  # one argument: Linux allows 128 KiB
    assert time.monotonic() - started < 10


def test_the_install_gets_a_copy_of_the_cache_that_goes_away(tmp_path: Path) -> None:
    cache, tmp = tmp_path / "cache", tmp_path / "tmp"
    tmp.mkdir()
    python = tmp_path / "python"
    python.write_text(f'#!/bin/sh\necho "$A|$1|$3|$4"\nexec {sys.executable} -c "$TRY" "$2"\n')
    python.chmod(0o755)

    def installing(cmd: str) -> subprocess.CompletedProcess[str]:
        script = _BEFORE.replace("/cache/poetry", str(cache)).replace(_PYTHON, str(python)) + cmd
        return subprocess.run(  # noqa: S603  (fixed argv, test only)
            ["/bin/sh", "-c", script],
            env={
                "PATH": "/usr/bin:/bin",
                "TMPDIR": str(tmp),
                "TRY": "import sys; print(open(sys.argv[1]).read() == sys.stdin.read())",
            },
            input=_OFFLINE,
            capture_output=True,
            text=True,
            check=False,
        )

    got = installing("echo installed")  # there is no cache
    assert (got.returncode, got.stdout) == (1, "")
    assert "[mpilot] the package cache cannot be copied" in got.stderr
    assert list(tmp.iterdir()) == []

    (cache / "artifacts").mkdir(parents=True)
    (cache / "artifacts/$(touch oops)").write_text("one")
    got = installing(
        'A=1 poetry install "a b" && cd "$POETRY_CACHE_DIR/artifacts" && test ! -L . && test -L * '
        '&& rm -- * && echo two > "$(printf %s x)" && exit 3'
    )
    assert (got.returncode, got.stdout, got.stderr) == (3, "1|-I|install|a b\nTrue\n", "")
    assert (cache / "artifacts/$(touch oops)").read_text() == "one"
    assert list(tmp.iterdir()) == []


# --- the scripts that run in the container ------------------------------------------------------


def test_the_scripts_are_for_python_3_9() -> None:
    for _, text in _SCRIPTS:
        ast.parse(text, feature_version=(3, 9))
    assert len(json.dumps(_SCRIPTS)) < 100_000  # one argument: Linux allows 128 KiB


def test_poetry_starts_only_after_programs_are_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    done: list[Any] = []
    codes = {"lock": 0, "install": 0}

    def poetry(*args: str) -> int:
        done.append(args)
        return codes[args[0]]

    monkeypatch.setenv("POETRY_CACHE_DIR", str(tmp_path / "a/poetry"))
    monkeypatch.setattr(poetry_fetch, "environment", lambda: done.append("environment") or "env")
    monkeypatch.setattr(poetry_fetch, "refuse_programs", lambda: done.append("refused"))
    monkeypatch.setattr(poetry_fetch, "replace_what_runs_code", done.append)
    monkeypatch.setattr(poetry_fetch, "poetry", poetry)
    monkeypatch.setattr(poetry_fetch, "needs_of_script", lambda env, folder: done.append(folder))
    monkeypatch.setattr(poetry_fetch, "needs_of_projects", lambda env: done.append("projects"))
    monkeypatch.setenv("MPILOT_ANSWERS", "")
    monkeypatch.setattr(poetry_fetch, "project_needs", [])
    spec = {"lock": True, "options": ["--with=x"], "later": [["cffi"]], "scripts": ["", "p"]}
    spec |= {"answers": "mine", "regenerate": False}
    first = ["environment", "refused", "env"]
    install = ("install", "--no-root", "--with=x")

    assert poetry_fetch.main(spec) == 0
    assert done == [*first, ("lock",), install, "projects", "", "p"]
    assert os.environ["MPILOT_ANSWERS"] == "mine"
    assert poetry_fetch.project_needs == [["cffi"]]
    assert (tmp_path / "a/poetry").is_dir()  # there may be nothing to fetch
    done.clear()
    assert poetry_fetch.main({**spec, "regenerate": True}) == 0
    assert done == [*first, ("lock", "--regenerate"), install, "projects", "", "p"]
    done.clear()
    assert poetry_fetch.main({**spec, "lock": False}) == 0
    assert done == [*first, install, "", "p"]
    done.clear()
    codes["install"] = 4
    assert poetry_fetch.main(spec) == 4
    assert done == [*first, ("lock",), install]
    done.clear()
    codes["lock"] = 3
    assert poetry_fetch.main(spec) == 3
    assert done == [*first, ("lock",)]


@pytest.fixture
def fetched(monkeypatch: pytest.MonkeyPatch) -> list[set[str]]:
    """The build needs that are fetched. `nothing` cannot be."""
    calls: list[set[str]] = []

    def fetch(env: str, pool: str, needs: set[str]) -> None:
        assert (env, pool) == ("env", "pool")
        calls.append(set(needs))
        if "nothing" in needs:
            raise RuntimeError("there is no nothing")

    class ProjectBuilder:
        def __init__(self, source: Path, python_executable: str) -> None:
            table = tomllib.loads((source / "pyproject.toml").read_text())
            self.build_system_requires = set(table["build-system"]["requires"])

    monkeypatch.setitem(sys.modules, "build", SimpleNamespace(ProjectBuilder=ProjectBuilder))
    monkeypatch.setattr(poetry_fetch, "fetch", fetch)
    monkeypatch.setattr(poetry_fetch, "notes", [])
    monkeypatch.setattr(poetry_fetch, "project_needs", [["cffi"], ["nothing"]])
    return calls


CHEF = SimpleNamespace(_env="env", _pool="pool")


def test_what_a_build_needs_is_fetched_instead(tmp_path: Path, fetched: list[set[str]]) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "pyproject.toml").write_text(
        '[build-system]\nrequires = ["Hatchling>=1", "setuptools_scm"]\n'
    )
    needs = {"Hatchling>=1", "setuptools_scm"}
    expected = [needs, needs | {"editables"}, needs | {"cffi"}, needs | {"nothing"}]
    result = poetry_fetch.prepare(CHEF, source)
    assert result.is_file()  # Poetry removes it
    result.unlink()
    assert source.is_dir()
    assert fetched == expected
    note = "not downloaded, the build of source may need it: nothing"
    assert poetry_fetch.notes == [note]

    fetched.clear()
    archive = tmp_path / "a-1.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        tar.add(source, "a-1")
    archive_before = archive.read_bytes()
    assert poetry_fetch.prepare(CHEF, archive, output_dir=None) == archive
    assert archive.read_bytes() == archive_before
    assert fetched == expected

    fetched.clear()
    wheel = tmp_path / "a-1-py3-none-any.whl"
    assert poetry_fetch.prepare(CHEF, wheel) == wheel
    assert fetched == []


def test_a_build_without_its_needs_is_a_failure(tmp_path: Path, fetched: list[set[str]]) -> None:
    (tmp_path / "pyproject.toml").write_text('[build-system]\nrequires = ["nothing"]\n')
    with pytest.raises(RuntimeError):
        poetry_fetch.prepare(CHEF, tmp_path)


def test_what_a_build_script_needs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, fetched: list[set[str]]
) -> None:
    class Factory:
        def create_poetry(self, folder: Path) -> Any:
            needs = {"": ["tool"], "p": ["nothing"]}[str(folder.relative_to(tmp_path)).strip(".")]
            system = SimpleNamespace(requires=needs)
            return SimpleNamespace(pool="pool", pyproject=SimpleNamespace(build_system=system))

    monkeypatch.chdir(tmp_path)
    monkeypatch.setitem(sys.modules, "poetry", SimpleNamespace())
    monkeypatch.setitem(sys.modules, "poetry.factory", SimpleNamespace(Factory=Factory))
    poetry_fetch.needs_of_script("env", "")
    poetry_fetch.needs_of_script("env", "p")
    assert fetched == [{"tool"}, {"nothing"}]
    assert poetry_fetch.notes == ["not downloaded: what the build script of p needs"]


def test_what_the_builds_of_projects_need(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, fetched: list[set[str]]
) -> None:
    """Also of those that are not installed: they are in the lockfile."""

    class Factory:
        def create_poetry(self, folder: Path) -> Any:
            assert folder == tmp_path
            return SimpleNamespace(pool="pool")

    monkeypatch.chdir(tmp_path)
    monkeypatch.setitem(sys.modules, "poetry", SimpleNamespace())
    monkeypatch.setitem(sys.modules, "poetry.factory", SimpleNamespace(Factory=Factory))
    monkeypatch.setattr(poetry_fetch, "project_needs", [])
    for name, needs in (("libs/a", "nothing"), ("libs/b", "rare"), ("own", "poetry-core")):
        (tmp_path / name).mkdir(parents=True)
        (tmp_path / name / "pyproject.toml").write_text(f"[build-system]\nrequires = ['{needs}']")
        if name != "own":
            (tmp_path / name / "PKG-INFO").touch()
    poetry_fetch.needs_of_projects("env")
    assert fetched == [{"nothing"}, {"rare"}]
    assert poetry_fetch.notes == ["not downloaded: what the build of libs/a needs"]


def test_builds_start_from_nothing(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    class Env:
        _path = tmp_path

        @property
        def sys_path(self) -> list[str]:
            return ["where Poetry is"]

    class IsolatedEnv:
        def __init__(self, env: Any, pool: str) -> None:
            assert isinstance(env, Env)
            assert (env.sys_path, pool) == ([], "pool")
            assert env._path != tmp_path
            self.path = env._path

        def install(self, needs: set[str]) -> None:
            assert self.path.is_dir()
            done.append(needs)

    done: list[set[str]] = []
    monkeypatch.setitem(sys.modules, "poetry", SimpleNamespace())
    monkeypatch.setitem(sys.modules, "poetry.utils", SimpleNamespace())
    isolated = SimpleNamespace(IsolatedEnv=IsolatedEnv)
    monkeypatch.setitem(sys.modules, "poetry.utils.isolated_build", isolated)
    monkeypatch.setattr(poetry_fetch, "builds", set())
    env = Env()
    for needs in ({"a"}, {"a", "b"}, {"a"}):
        poetry_fetch.fetch(env, "pool", needs)
    assert done == [{"a"}, {"a", "b"}]
    assert (env.sys_path, env._path) == (["where Poetry is"], tmp_path)


@pytest.mark.parametrize(
    ("url", "name"),
    [
        ("https://e.com/x/six-1.0%2Blocal.tar.gz#sha256=1", "six-1.0+local.tar.gz"),
        ("https://e.com/x/%2Fcache%2Fsix.whl", "six.whl"),
        ("https://e.com/x/..%2F..%2Fsix.whl?a=/b", "six.whl"),
        ("https://e.com/x/", "x"),
        ("https://e.com", "e.com"),
    ],
)
def test_the_name_of_a_download_is_no_path(url: str, name: str) -> None:
    assert poetry_fetch.file_name(SimpleNamespace(url=url)) == name


def test_all_that_runs_code_is_replaced(monkeypatch: pytest.MonkeyPatch) -> None:
    """And a Poetry that has none of that name is refused."""
    names = {
        "core.packages.utils.link": {"Link": ["filename"]},
        "inspection.info": {"PackageInfo": ["from_directory"]},
        "inspection": {},
        "installation.chef": {"Chef": ["prepare"]},
        "installation.wheel_installer": {"WheelInstaller": ["install"]},
        "plugins.plugin_manager": {"PluginManager": ["add_project_plugin_path", "load_plugins"]},
        "utils.authenticator": {"Authenticator": ["request"]},
        "utils.env": {"EnvManager": ["create_venv"]},
    }
    places: list[tuple[Any, str]] = []
    for module, classes in names.items():
        fake = SimpleNamespace(
            **{name: type(name, (), dict.fromkeys(each, "old")) for name, each in classes.items()}
        )
        monkeypatch.setitem(sys.modules, f"poetry.{module}", fake)
        places += [(getattr(fake, name), x) for name, each in classes.items() for x in each]
    for package in ("", ".core", ".core.packages", ".core.packages.utils", ".installation"):
        monkeypatch.setitem(sys.modules, f"poetry{package}", SimpleNamespace())
    monkeypatch.setitem(sys.modules, "poetry.plugins", SimpleNamespace())
    monkeypatch.setitem(sys.modules, "poetry.utils", SimpleNamespace())
    inspection = sys.modules["poetry.inspection.info"]
    monkeypatch.setattr(sys.modules["poetry.inspection"], "info", inspection, raising=False)
    with pytest.raises(AttributeError, match="extractall"):
        poetry_fetch.replace_what_runs_code("env")
    monkeypatch.setattr(inspection, "extractall", "old", raising=False)
    poetry_fetch.replace_what_runs_code("env")
    places.append((inspection, "extractall"))
    assert [name for where, name in places if getattr(where, name) == "old"] == []
    assert sys.modules["poetry.utils.env"].EnvManager.create_venv(1, force=True) == "env"


def test_a_source_package_cannot_change_the_settings(tmp_path: Path) -> None:
    archive = tmp_path / "a-1.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        for name in ("a-1/PKG-INFO", "a-1/poetry.toml", "a-1/a.py"):
            info = tarfile.TarInfo(name)
            info.size = 1
            tar.addfile(info, io.BytesIO(b"x"))
    poetry_fetch.unpack_metadata(archive, tmp_path / "to", zip=False)
    names = [str(p.relative_to(tmp_path / "to")) for p in tmp_path.glob("to/**/*") if p.is_file()]
    assert names == ["source/PKG-INFO"]


# --- the answers of the index -------------------------------------------------------------------


def answer(status: int = 200, content: bytes = b"{}", kind: str | None = "x/y") -> Any:
    response = requests.Response()
    response.status_code = status
    response.url = "https://e.com/moved"
    response.encoding = "utf-8"
    response._content = content
    if kind:
        response.headers["Content-Type"] = kind
    return response


@pytest.fixture
def offline(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Any:
    """`poetry_offline.request`, as a call."""
    monkeypatch.setenv("MPILOT_CACHE", str(tmp_path / "poetry"))
    monkeypatch.setenv("MPILOT_ANSWERS", "mine")
    monkeypatch.setattr(index_answers, "known", {})
    monkeypatch.setitem(sys.modules, "poetry", SimpleNamespace())
    monkeypatch.setitem(sys.modules, "poetry.exceptions", SimpleNamespace(PoetryError=RuntimeError))
    return lambda method, url, **options: poetry_offline.request(None, method, url, **options)


URL = "https://pypi.org/simple/six/"
JSON = {"Accept": "application/json"}


def test_an_answer_is_given_again(offline: Any) -> None:
    asked = []

    def request(_self: Any, method: str, url: str, raise_for_status: bool, **options: Any) -> Any:
        asked.append((method, url, raise_for_status, options))
        return answers.pop(0)

    fetching = poetry_fetch.remembering(request)
    content = b"\xff\n{a}\n"
    answers = [answer(content=content), answer(content=b"json"), answer(404, kind=None)]
    assert fetching(None, "GET", URL, timeout=3).content == content
    assert fetching(None, "get", URL, headers=JSON).content == b"json"
    with pytest.raises(requests.HTTPError):
        fetching(None, "get", URL + "no")
    assert asked == [
        ("GET", URL, False, {"timeout": 3}),
        ("get", URL, False, {"headers": JSON}),
        ("get", URL + "no", False, {}),
    ]

    again = offline("get", URL)
    assert (again.status_code, again.content, again.url) == (200, content, "https://e.com/moved")
    assert (again.headers["Content-Type"], again.encoding) == ("x/y", "utf-8")
    assert offline("get", URL, headers=JSON, timeout=3).content == b"json"
    assert offline("get", URL + "no", raise_for_status=False).status_code == 404
    with pytest.raises(requests.HTTPError):
        offline("get", URL + "no")

    answers = [answer(content=b"newer")]
    fetching(None, "get", URL)
    index_answers.known.clear()  # another process
    assert offline("get", URL).content == b"newer"


@pytest.mark.parametrize(
    ("method", "status", "options"),
    [
        ("head", 200, {}),
        ("post", 200, {}),
        ("get", 200, {"stream": True}),
        ("get", 200, {"headers": {"Range": "bytes=0-1"}}),
        ("get", 503, {"raise_for_status": False}),
    ],
)
def test_other_answers_are_not_kept(
    offline: Any, tmp_path: Path, method: str, status: int, options: dict[str, Any]
) -> None:
    fetching = poetry_fetch.remembering(lambda *_, **__: answer(status))
    assert fetching(None, method, URL, **options).status_code == status
    assert not (tmp_path / "poetry").exists()
    with pytest.raises(RuntimeError, match=f"not fetched, and there is no network: {URL}"):
        offline(method, URL, **options)


def test_only_a_plain_get_is_answered(offline: Any) -> None:
    poetry_offline.keep_response(URL, None, answer())
    assert offline("GET", URL).content == b"{}"
    for method, options in (("head", {}), ("post", {}), ("get", {"stream": True})):
        with pytest.raises(RuntimeError, match="there is no network"):
            offline(method, URL, **options)


def test_a_fetch_has_its_own_answers(offline: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """Another run can fetch between the fetch of this one and its install."""
    poetry_offline.keep_response(URL, None, answer(content=b"mine"))
    monkeypatch.setenv("MPILOT_ANSWERS", "another")
    poetry_offline.keep_response(URL, None, answer(content=b"theirs"))
    monkeypatch.setenv("MPILOT_ANSWERS", "mine")
    assert offline("get", URL).content == b"mine"


def test_an_answer_that_was_changed_is_none(offline: Any) -> None:
    poetry_offline.keep_response(URL, None, answer(content=b"mine"))
    file = index_answers.folder() / hashlib.sha256(b"mine").hexdigest()
    assert file.read_bytes() == b"mine"
    file.write_bytes(b"theirs")
    with pytest.raises(RuntimeError, match="there is no network"):
        offline("get", URL)
    poetry_offline.keep_response(URL, None, answer(content=b"mine"))
    assert offline("get", URL).content == b"mine"  # the next fetch repairs it


def test_a_thread_does_not_see_half_of_the_answers(
    offline: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    for each in ("a", "b"):
        poetry_offline.keep_response(URL + each, None, answer())
    loads, sizes = json.loads, []

    def reading(line: bytes) -> Any:
        sizes.append(len(index_answers.known))
        return loads(line)

    monkeypatch.setattr(index_answers.json, "loads", reading)
    assert offline("get", URL + "a").content == b"{}"
    assert sizes == [0, 0]
    assert len(index_answers.known) == 2


def test_an_answer_is_written_whole(offline: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """The cache is shared: a file of that name is complete from the start."""
    folder, replace, seen = index_answers.folder(), os.replace, []

    def replacing(new: str, name: Path) -> None:
        seen.append((name.exists(), Path(new).parent == folder, Path(new).read_bytes()))
        replace(new, name)

    monkeypatch.setattr(os, "replace", replacing)
    poetry_offline.keep_response(URL, None, answer())
    poetry_offline.keep_response(URL + "x", None, answer())  # the same content
    assert seen == [(False, True, b"{}"), (True, True, b"{}")]
    names = [hashlib.sha256(b"{}").hexdigest(), "fetch-mine"]
    assert sorted(each.name for each in folder.iterdir()) == sorted(names)
