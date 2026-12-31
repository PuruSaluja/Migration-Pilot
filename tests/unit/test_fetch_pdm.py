"""P2-22i (SPEC §9.3): the plan for the fetch of PDM, and the scripts that carry it out. What PDM
then does is `test_fetch_pdm_docker.py`."""

from __future__ import annotations

import ast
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

import httpx
import pytest
from test_fetch_pip import TESTS, tree_of

from mpilot.detect.env import DetectOverrides, detect_env
from mpilot.verify import index_answers, pdm_fetch
from mpilot.verify.fetch import PYPI_HOSTS, FetchPlan
from mpilot.verify.fetch_pdm import (
    _BEFORE,
    _OFFLINE,
    _PYTHON,
    _SCRIPTS,
    _read_command,
    plan_pdm_fetch,
)
from mpilot.verify.pdm_offline import ask_through, transport
from mpilot.verify.python_metadata import MAX_PYPROJECT

ROOT = "[project]\nname = 'root'\nversion = '1'\n"


def planned(
    files: Mapping[str, str | bytes],
    cmd: str | None = None,
    *,
    update_lock: bool = False,
    lock: bool = True,
) -> FetchPlan:
    data = {k: v.encode() if isinstance(v, str) else v for k, v in files.items()}
    tree = tree_of({**TESTS, **({"pdm.lock": b""} if lock else {}), **data})
    user = DetectOverrides(install_cmd=cmd)
    env = detect_env(tree, image_ref=lambda tag: f"{tag}@sha256:{'0' * 64}", user=user)
    plan = plan_pdm_fetch(env, tree, env.profile.install_cmd, update_lock)
    assert plan is not None
    return plan


def spec_of(plan: FetchPlan) -> dict[str, Any]:
    spec = json.loads(plan.argv[-1])
    assert isinstance(spec, dict)
    return spec


def settings(plan: FetchPlan, path: str = "pyproject.toml") -> dict[str, Any]:
    return tomllib.loads(plan.files[path].data.decode())


# --- the plan ------------------------------------------------------------------------------------


FROZEN = ["install", "--frozen-lockfile"]


def test_a_frozen_install() -> None:
    plan = planned({"pyproject.toml": ROOT, "pdm.lock": b"locked"})
    assert plan.files.keys() == {"pyproject.toml", "PKG-INFO", "pdm.lock"}
    assert plan.files["pdm.lock"].data == b"locked"
    assert (plan.hosts, plan.take, plan.notes) == (PYPI_HOSTS, (), ())
    spec = spec_of(plan)
    answers = spec.pop("answers")
    assert spec == {"steps": [["install", "--frozen-lockfile"]], "later": []}
    assert plan.before == f"{_BEFORE}export MPILOT_ANSWERS={answers}; "
    assert len(answers) == 16
    assert spec_of(planned({"pyproject.toml": ROOT}))["answers"] != answers
    assert plan.argv[:4] == (
        *("/usr/bin/env", "PDM_CHECK_UPDATE=false", "MPILOT_CACHE=/cache/pdm", _PYTHON),
    )
    assert [name.rpartition(".")[2] for name, _ in json.loads(plan.argv[-2])] == [
        *("pip_fetch", "index_answers", "pdm_offline", "pdm_fetch"),
    ]


@pytest.mark.parametrize(
    ("cmd", "update_lock", "lock", "steps", "again"),
    [
        ("pdm install -G a", False, True, [["install", "-G", "a"]], None),
        # Only the install can know the version of a project that has to be built for it.
        (
            *("pdm install -G a", True, True),
            [["lock", "--update-reuse"], ["install", "-G", "a"]],
            "lock --update-reuse",
        ),
        (
            *("pdm install --no-lock -G a --prod", False, False),
            [["lock", "-G", "a", "--prod"], ["install", "--no-lock", "-G", "a", "--prod"]],
            "lock -G a --prod",
        ),
        (
            *("pdm install --plugins && pdm install -d", False, False),
            [["lock", "-d"], ["install", "--plugins"], ["install", "-d"]],
            "lock -d",
        ),
        (
            *("pdm install --plugins", False, False),
            [["lock"], ["install", "--plugins"]],
            "lock",
        ),
        *(
            ("pdm lock -G b && pdm install", update, there, [["lock", "-G", "b"], ["install"]], "")
            for update in (False, True)
            for there in (False, True)
        ),
        # Not PDM's own command: it may use a lockfile and make none.
        (
            *("make install", False, False),
            [["lock", "-G", ":all"], ["install"]],
            "lock -G :all",
        ),
        ("make install", False, True, [["install", "--frozen-lockfile"]], None),
        # `pdm lock` in a command we cannot read: these write no lockfile, or not a whole one.
        *(
            (f"pdm lock {option} && pdm install --frozen-lockfile", update, True, steps, again)
            for option in ("--check", "--refresh")
            for update, steps, again in (
                (False, [["install", "--frozen-lockfile"]], None),
                (True, [["lock", "--update-reuse"], FROZEN], "lock --update-reuse"),
            )
        ),
        (None, True, True, [["lock", "-G", ":all"], ["install"]], ""),
        (None, False, False, [["lock", "-G", ":all"], ["install"]], ""),
    ],
)
def test_the_lockfile_is_made_in_the_fetch_and_in_the_install(
    cmd: str | None, update_lock: bool, lock: bool, steps: list[list[str]], again: str | None
) -> None:
    root = ROOT + "[tool.pdm]\n"
    plan = planned({"pyproject.toml": root}, cmd, update_lock=update_lock, lock=lock)
    if cmd is None:
        user = detect_env(
            tree_of(
                {**TESTS, "pyproject.toml": root.encode(), **({"pdm.lock": b""} if lock else {})}
            ),
            image_ref=lambda tag: f"{tag}@sha256:{'0' * 64}",
        )
        tree = tree_of(
            {**TESTS, "pyproject.toml": root.encode(), **({"pdm.lock": b""} if lock else {})}
        )
        found = plan_pdm_fetch(user, tree, user.install_unfrozen_cmd.value, update_lock)
        assert found is not None
        plan = found
    assert spec_of(plan)["steps"] == steps
    assert plan.take == (() if again is None else ("pdm.lock",))
    # It makes no environment, and if it fails nothing of the command runs.
    before = plan.before.partition("export MPILOT_ANSWERS=")[2].partition("; ")[2]
    assert before == (f"MPILOT_PYTHON=/usr/local/bin/python pdm {again} || exit; " if again else "")


def test_other_tools_are_not_pdms() -> None:
    tree = tree_of({**TESTS, "requirements.txt": b"six\n"})
    env = detect_env(tree, image_ref=lambda tag: f"{tag}@sha256:{'0' * 64}")
    assert plan_pdm_fetch(env, tree, env.profile.install_cmd, False) is None


PYPROJECT = """[project]
name = "root"
dynamic = ["version"]
requires-python = ">=3.10"
dependencies = ["z", "own @ file:///${PROJECT_ROOT}/libs/own", "out @ file:///elsewhere"]
readme = "README.md"
scripts = {x = "root:main"}
[project.optional-dependencies]
fast = ["c @ {root:uri}/other/c", "v @ file:///${PROJECT_ROOT}/vendor/v-1.0-py3-none-any.whl"]
[build-system]
requires = ["pdm-backend"]
build-backend = "backend"
backend-path = ["."]
[dependency-groups]
dev = ["pytest", {include-group = "test"}]
[tool.pdm]
distribution = true
plugins = ["plug"]
version = {source = "call", getter = "secret:f"}
[tool.pdm.dev-dependencies]
test = ["-e file:///${PROJECT_ROOT}/libs/b#egg=b", "-e ./libs/d[x]"]
[tool.pdm.resolution]
no-binary = ["six"]
[tool.pdm.resolution.overrides]
six = "1"
o = "file:///${PROJECT_ROOT}/libs/o"
[tool.pdm.scripts]
pre_install = "secret"
[tool.pdm.build]
x = "secret"
[tool.pdm.options]
lock = ["--no-cross-platform"]
[[tool.pdm.source]]
name = "i"
url = "https://e.com"
[tool.black]
x = 1
"""


def test_the_clean_copy_has_the_projects_and_no_code() -> None:
    files = {
        "pyproject.toml": PYPROJECT,
        "pdm.toml": """cache_dir = "elsewhere"
use_uv = false
[venv]
backend = "conda"
[python]
use_venv = false
[install]
cache = true
[strategy]
inherit_metadata = false
save = "exact"
[pypi]
url = "https://pypi.org/simple"
username = "me"
password = "secret"
[pypi.i]
url = "https://e.com"
password = "secret"
""",
        "libs/b/pyproject.toml": '[project]\nname = "B_b"\ndynamic = ["version", "dependencies"]\n'
        "[tool.setuptools.dynamic]\ndependencies = {file = 'r.txt'}\nversion = {attr = 'b.V'}\n",
        "libs/b/r.txt": "six\n",
        "libs/b/b.py": "secret",
        "libs/own/pyproject.toml": "[tool.poetry]\nname = 'own'\nversion = '1'\nbuild = 'secret'\n"
        "[tool.poetry.dependencies]\nnext = {path = '../next'}\nup = {path = '../../..'}\n",
        "libs/next/pyproject.toml": "[project]\nname = 'next'\nversion = '2'\n",
        "libs/unused/pyproject.toml": ROOT,
        "libs/d/pyproject.toml": ROOT,
        "libs/o/pyproject.toml": ROOT,
        "other/c/setup.py": "setup(name='c', version='3', install_requires=['x'], "
        "setup_requires=['cffi'])",
        "vendor/v-1.0-py3-none-any.whl": b"\0",
        "app.py": "secret",
        ".pdm-plugins/lib/evil.py": "secret",
        ".pdm-python": "secret",
    }
    plan = planned(files)
    names = ("", "libs/b/", "libs/own/", "libs/next/", "libs/d/", "libs/o/", "other/c/")
    assert plan.files.keys() == {
        *("pdm.lock", "pdm.toml", "vendor/v-1.0-py3-none-any.whl"),
        *(f"{name}{file}" for name in names for file in ("PKG-INFO", "pyproject.toml")),
    }
    given = tomllib.loads(PYPROJECT)
    pdm = given["tool"]["pdm"]
    copy = settings(plan)
    assert copy == {
        "project": {
            key: value
            for key, value in given["project"].items()
            if key not in ("readme", "scripts")
        },
        "build-system": {"requires": ["pdm-backend"], "build-backend": "backend"},
        "dependency-groups": given["dependency-groups"],
        "tool": {
            "pdm": {
                key: pdm[key]
                for key in ("dev-dependencies", "resolution", "source", "distribution", "plugins")
            }
        },
    }
    assert settings(plan, "pdm.toml") == {
        "strategy": {"inherit_metadata": False},
        "pypi": {"url": "https://pypi.org/simple", "i": {"url": "https://e.com"}},
    }
    assert "build" not in settings(plan, "libs/own/pyproject.toml")["tool"]["poetry"]
    assert not any(b"secret" in blob.data for blob in plan.files.values())
    info = plan.files["libs/b/PKG-INFO"].data.decode()
    assert "Name: B_b\n" in info
    assert "Requires-Dist: six\n" in info
    assert plan.files["PKG-INFO"].data.decode().endswith("\nRequires-Python: >=3.10\n")
    assert spec_of(plan)["later"] == [["cffi"]]
    assert plan.notes == ()


def test_the_other_lockfile() -> None:
    files = {"pyproject.toml": ROOT + "[tool.pdm]\n", "pdm.toml": "[lock]\nformat = 'pylock'\n"}
    assert planned(files, lock=False).take == ("pylock.toml",)
    assert planned({**files, "pylock.toml": "x"}, update_lock=True).take == ("pylock.toml",)
    assert planned({**files, "pylock.toml": "x"}).files["pylock.toml"].data == b"x"
    assert planned(files, update_lock=True).take == ("pdm.lock",)  # PDM keeps the one there is
    old = {"pyproject.toml": ROOT + "[tool.pdm]\n", ".pdm.toml": files["pdm.toml"]}
    assert planned(old, lock=False).take == ("pylock.toml",)


def test_a_project_in_poetrys_way() -> None:
    """PDM reads it if there is no `[project]`."""
    poetry = "[tool.poetry]\nname = 'x'\nversion = '1'\n[tool.poetry.dependencies]\na = '*'\n"
    plan = planned({"pyproject.toml": poetry})
    assert settings(plan) == tomllib.loads(poetry)
    assert plan.notes == ()
    assert "tool" not in settings(planned({"pyproject.toml": ROOT + poetry}))


def test_options_in_the_settings() -> None:
    def options(text: str, cmd: str = "pdm lock -G a && pdm install") -> tuple[Any, ...]:
        plan = planned({"pyproject.toml": f"{ROOT}[tool.pdm.options]\n{text}\n"}, cmd)
        assert "tool" not in settings(plan)  # PDM would use them as they are
        return (*spec_of(plan)["steps"], *plan.notes)

    assert options("lock = ['-S', 'static_urls']\ninstall = ['--no-self']") == (
        ["lock", "-S", "static_urls", "-G", "a"],
        ["install", "--no-self"],
    )
    text = "sync = ['-G', 'b']\ninstall = ['-G', 'c']\nlock = ['-S', 'static_urls']"
    assert options(text, "pdm sync") == (["install", "-G", "b", "--frozen-lockfile"],)
    note = "`[tool.pdm.options]` has unknown options for `lock`: not used"
    for text in ("lock = ['-L', 'x']", f"lock = {['-G', 'x' * 6000]}", f"lock = {['-d'] * 2000}"):
        assert options(text) == (["lock", "-G", "a"], ["install"], note)
    for text in ("lock = 'x'", "lock = [1]", "add = ['x']"):
        assert options(text) == (["lock", "-G", "a"], ["install"])


def test_what_cannot_be_read_is_said() -> None:
    root = ROOT + "dependencies = ['p @ file:///${PROJECT_ROOT}/p']\n"
    plan = planned({"pyproject.toml": root, "p/setup.py": "setup(install_requires=f())"})
    assert plan.notes == (
        "p: could not be read without running it: `install_requires` in setup.py",
    )
    plan = planned({"pyproject.toml": ROOT, "pdm.toml": "x = ["})
    assert plan.notes == ("pdm.toml, it is not valid TOML",)
    plan = planned({"pyproject.toml": ROOT, "pdm.toml": "use_uv = true"})
    assert plan.notes == ("`use_uv` is not used: PDM itself installs",)
    plan = planned({"pyproject.toml": ROOT}, cmd="make install")
    assert plan.notes == ("install_cmd is not a plain `pdm install`: fetched for the detected one",)
    assert spec_of(plan)["steps"] == [["install", "--frozen-lockfile"]]


def test_packages_from_git_are_named() -> None:
    text = """[project]
name = "root"
version = "1"
dependencies = ["a @ git+https://e.com/a", "x"]
[project.optional-dependencies]
more = ["b @ git+https://e.com/b"]
[dependency-groups]
dev = ["c @ git+https://e.com/c", {include-group = "x"}]
[tool.pdm.dev-dependencies]
d = ["-e git+https://e.com/d#egg=d"]
[tool.pdm.resolution.overrides]
e = "git+https://e.com/e"
x = "1.0"
"""
    lock = """[[package]]
name = "h"
version = "1"
git = "https://e.com/h"

[[package]]
name = "x"
version = "1"
summary = "git"
"""
    other = '[[packages]]\nname = "i"\n[packages.vcs]\ntype = "git"\n'
    other += '[[packages]]\nname = "j"\nvcs = {type = "git"}\n[[packages]]\nname = "k"\n'
    plan = planned({"pyproject.toml": text, "pdm.lock": lock, "pylock.toml": other})
    assert sorted(set(plan.from_git())) == ["a", "b", "c", "d", "e", "h", "i", "j"]


@pytest.mark.parametrize(
    ("cmd", "expected"),
    [
        ("pdm install", [["install"]]),
        ("pdm sync --clean", [["sync"]]),
        ("pdm install -G a,b --with=c --without d --prod --no-default", [
            ["install", "-G", "a,b", "--with", "c", "--without", "d", "--prod", "--no-default"]
        ]),
        ("pdm install -v -x --check -k post_install --skip=:all", [["install"]]),
        ("pdm install --no-self --no-editable", [["install", "--no-self", "--no-editable"]]),
        (
            "pdm lock -G :all --python '>=3.9' && pdm lock --platform linux --append && pdm sync",
            [
                ["lock", "-G", ":all", "--python", ">=3.9"],
                ["lock", "--platform", "linux", "--append"],
                ["sync"],
            ],
        ),
        ("pdm lock", None),
        ("pdm lock --check && pdm install", None),
        ("pdm lock --refresh && pdm install", None),
        ("pdm lock -L other && pdm install", None),
        ("pdm install -L other", None),
        ("pdm install --append", None),
        ("pdm install --venv x", None),
        ("pdm install --override x", None),
        ("pdm install -G", None),
        ("pdm install -G --prod", None),
        ("pdm install -G '$(x)'", None),
        ("pdm install && make", None),
        ("pdm -p x install", None),
        ("pdm run install", None),
        ("pdm", None),
        ("PDM_CACHE_DIR=/x pdm install", None),
        ("pip install pdm", None),
        ("pdm install 'x", None),
        ("", None),
    ],
)  # fmt: skip
def test_what_an_install_command_asks_for(cmd: str, expected: list[list[str]] | None) -> None:
    assert _read_command(cmd) == expected


def many(count: int) -> str:
    each = ", ".join(f"'p{n} @ file:///${{PROJECT_ROOT}}/p{n}'" for n in range(count))
    return f"{ROOT}dependencies = [{each}]\n"


@pytest.mark.parametrize(
    ("files", "note"),
    [
        (
            {"pyproject.toml": f"{ROOT}[tool.pdm.resolution]\n{'.'.join('a' * 2000)} = 1\n"},
            "deeply",
        ),
        ({"pyproject.toml": "#" * MAX_PYPROJECT + "\n[tool.pdm]"}, "too large"),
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
    ],
)
def test_a_repository_costs_little_to_read(files: dict[str, str], note: str) -> None:
    started = time.monotonic()
    plan = planned(files)
    assert any(note in each for each in plan.notes), plan.notes
    assert len(plan.argv[-1]) < 100_000  # one argument: Linux allows 128 KiB
    assert time.monotonic() - started < 10


def test_the_install_has_a_cache_that_goes_away(tmp_path: Path) -> None:
    tmp = tmp_path / "tmp"
    tmp.mkdir()
    python = tmp_path / "python"
    python.write_text(f'#!/bin/sh\necho "$A|$1|$3|$4"\nexec {sys.executable} -c "$TRY" "$2"\n')
    python.chmod(0o755)

    def installing(cmd: str) -> subprocess.CompletedProcess[str]:
        script = _BEFORE.replace(_PYTHON, str(python)) + cmd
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

    got = installing(
        'A=1 pdm install "a b" && echo "$PDM_USE_UV $MPILOT_CACHE" && mkdir "$PDM_CACHE_DIR" '
        '&& cd "$PDM_CACHE_DIR/.." && pwd && exit 3'
    )
    assert got.returncode == 3, got.stderr
    first, read, exported, where = got.stdout.splitlines()
    assert (first, read, exported) == ("1|-I|install|a b", "True", "false /cache/pdm")
    assert Path(where).parent == tmp
    assert list(tmp.iterdir()) == []

    tmp.rmdir()
    got = installing("echo installed")
    assert (got.returncode, got.stdout) == (1, "")
    assert "[mpilot] the package cache cannot be prepared" in got.stderr


# --- the scripts that run in the container ------------------------------------------------------


def test_the_scripts_are_for_python_3_9() -> None:
    for _, text in _SCRIPTS:
        ast.parse(text, feature_version=(3, 9))
    assert len(json.dumps(_SCRIPTS)) < 100_000  # one argument: Linux allows 128 KiB


def test_pdm_starts_only_after_programs_are_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    done: list[Any] = []
    codes = {"lock": 0, "install": 0}

    def pdm(*args: str) -> int:
        done.append(args)
        return codes[args[0]]

    monkeypatch.setenv("MPILOT_CACHE", str(tmp_path / "a/pdm"))
    monkeypatch.setenv("MPILOT_ANSWERS", "")
    monkeypatch.setenv("PDM_CACHE_DIR", "/cache/pdm")
    monkeypatch.setattr(pdm_fetch, "pythons", lambda: done.append("asked") or "pythons")
    monkeypatch.setattr(pdm_fetch, "refuse_programs", lambda: done.append("refused"))
    monkeypatch.setattr(pdm_fetch, "replace_what_runs_code", done.append)
    monkeypatch.setattr(pdm_fetch, "pdm", pdm)
    monkeypatch.setattr(pdm_fetch, "project_needs", [])
    monkeypatch.setattr(pdm_fetch, "notes", ["one", "two", "one"])
    spec = {"answers": "mine", "steps": [["lock", "-G", "x"], ["install"]], "later": [["cffi"]]}
    first = ["asked", "refused", "pythons"]

    assert pdm_fetch.main(spec) == 0
    assert done == [*first, ("lock", "-G", "x"), ("install",)]
    assert os.environ["MPILOT_ANSWERS"] == "mine"
    assert pdm_fetch.project_needs == [["cffi"]]
    assert capsys.readouterr().err == "[mpilot] one\n[mpilot] two\n"
    # What PDM knows from an earlier fetch it would not ask, and the install could not.
    fresh = Path(os.environ["PDM_CACHE_DIR"])
    assert [each.name for each in fresh.iterdir()] == ["http"]
    assert (fresh / "http").resolve() == tmp_path / "a/pdm/http"
    done.clear()
    codes["lock"] = 3
    assert pdm_fetch.main(spec) == 3
    assert done == [*first, ("lock", "-G", "x")]


@pytest.fixture
def fetched(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """The build needs that are fetched. `nothing` cannot be."""
    calls: list[list[str]] = []

    def fetch(environment: str, needs: list[str]) -> None:
        assert environment == "env"
        calls.append(needs)
        if "nothing" in needs:
            raise RuntimeError("there is no nothing")

    default = {"build-backend": "x", "requires": ["setuptools>=61"]}
    builder = SimpleNamespace(EnvBuilder=SimpleNamespace(DEFAULT_BACKEND=default))
    for name in ("pdm", "pdm.builders"):
        monkeypatch.setitem(sys.modules, name, SimpleNamespace())
    monkeypatch.setitem(sys.modules, "pdm.builders.base", builder)
    metadata = SimpleNamespace(PathDistribution=str)
    compat = SimpleNamespace(tomllib=tomllib, importlib_metadata=metadata)
    monkeypatch.setitem(sys.modules, "pdm.compat", compat)
    monkeypatch.setattr(pdm_fetch, "fetch", fetch)
    monkeypatch.setattr(pdm_fetch, "notes", [])
    monkeypatch.setattr(pdm_fetch, "project_needs", [])
    return calls


def prepared(source: Path | None = None, cached: str | None = None) -> Any:
    candidate = SimpleNamespace(name="a", version="1")
    return SimpleNamespace(
        environment="env",
        candidate=candidate,
        _cached=cached,
        _unpacked_dir=source,
        _obtain=lambda allow_all: None,
    )


def test_what_a_build_needs_is_fetched_instead(
    tmp_path: Path, fetched: list[list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pdm_fetch, "project_needs", [["cffi"], ["nothing"]])
    assert pdm_fetch.build(prepared(cached="/x/a.whl")) == Path("/x/a.whl")
    assert fetched == []
    assert pdm_fetch.build(prepared(tmp_path)) == tmp_path  # it has no pyproject.toml
    assert fetched == [["setuptools>=61"], ["wheel"], ["cffi"], ["nothing"]]
    note = "not downloaded, the build of a may need it: nothing"
    assert pdm_fetch.notes == [note]
    fetched.clear()
    needs = ["Hatchling>=1", "setuptools_scm"]
    (tmp_path / "pyproject.toml").write_text(f"[build-system]\nrequires = {needs}\n")
    pdm_fetch.build(prepared(tmp_path))
    assert fetched == [needs, ["editables"], ["cffi"], ["nothing"]]
    (tmp_path / "pyproject.toml").write_text('[build-system]\nrequires = ["nothing"]\n')
    with pytest.raises(RuntimeError):
        pdm_fetch.build(prepared(tmp_path))


def test_metadata_is_what_was_published(tmp_path: Path, fetched: list[list[str]]) -> None:
    (tmp_path / "PKG-INFO").write_text("Name: A\nVersion: 2\nRequires-Dist: six\n")
    (tmp_path / "pyproject.toml").write_text('[build-system]\nrequires = ["nothing"]\n')
    self = prepared(tmp_path)
    folder = Path(pdm_fetch.metadata(self, tmp_path, "/parent"))
    assert folder.name == "A-2.dist-info"
    assert "Requires-Dist: six\n" in (folder / "METADATA").read_text()
    assert self._metadata_dir == str(folder)
    # The install builds it to know, and PDM can go on if that fails.
    assert fetched == [["nothing"]]
    assert pdm_fetch.notes == ["not downloaded: what the build of a needs"]


def test_a_path_is_from_the_project_that_says_it(
    tmp_path: Path, fetched: list[list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    class Backend:
        def __init__(self, root: Path) -> None:
            self.root = root

        def expand_line(self, line: str) -> str:
            return line.replace("file:///${PROJECT_ROOT}", self.root.as_uri())

    def by_spec(spec: dict[str, Any]) -> type[Backend]:
        assert spec == {"requires": ["pdm-backend"]}
        return Backend

    backends = SimpleNamespace(get_backend_by_spec=by_spec)
    monkeypatch.setitem(sys.modules, "pdm.models", SimpleNamespace())
    monkeypatch.setitem(sys.modules, "pdm.models.backends", backends)
    (tmp_path / "pyproject.toml").write_text('[build-system]\nrequires = ["pdm-backend"]\n')
    line = "Requires-Dist: b @ file:///${PROJECT_ROOT}/../b"
    (tmp_path / "PKG-INFO").write_text(f"Name: a\nVersion: 2\n{line}\n")
    folder = Path(pdm_fetch.metadata(prepared(tmp_path), tmp_path, "/parent"))
    expected = f"Requires-Dist: b @ {tmp_path.as_uri()}/../b\n"
    assert expected in (folder / "METADATA").read_text()


def test_builds_start_from_nothing_and_are_tried_again(monkeypatch: pytest.MonkeyPatch) -> None:
    done: list[tuple[list[str], str]] = []
    fails = [False]

    def install_requirements(needs: list[Any], environment: Any, allow_uv: bool) -> None:
        assert not allow_uv
        assert all(need.groups == ["default"] for need in needs)
        done.append(([need.name for need in needs], environment["prefix"]))
        if fails[0]:
            raise RuntimeError

    def environment(project: str, **options: Any) -> dict[str, Any]:
        assert (project, options["python"]) == ("project", "/python")
        return options

    fakes = {
        "pdm": {},
        "pdm.installers": {},
        "pdm.models": {},
        "pdm.environments": {"PythonEnvironment": environment},
        "pdm.installers.core": {"install_requirements": install_requirements},
        "pdm.models.requirements": {"parse_requirement": lambda x: SimpleNamespace(name=x)},
    }
    for name, content in fakes.items():
        monkeypatch.setitem(sys.modules, name, SimpleNamespace(**content))
    monkeypatch.setattr(pdm_fetch, "builds", set())
    env = SimpleNamespace(project="project", interpreter=SimpleNamespace(path=Path("/python")))
    for needs in (["a"], ["a", "b"], ["b", "a"], ["a"], []):
        pdm_fetch.fetch(env, needs)
    assert [needs for needs, _ in done] == [["a"], ["a", "b"]]
    assert all(not [*Path(prefix).iterdir()] for _, prefix in done)
    fails[0] = True
    for _ in range(2):  # PDM tries once more, and must see it fail again
        with pytest.raises(RuntimeError):
            pdm_fetch.fetch(env, ["c"])
    assert len(done) == 4


def test_all_that_runs_code_is_replaced(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """And a PDM that has none of that name is refused."""
    names = {
        "pdm.cli.hooks": {"HookManager": ["try_emit"]},
        "pdm.core": {"Core": ["load_plugins"]},
        "pdm.installers.manager": {"InstallManager": ["install"]},
        "pdm.models.candidates": {"PreparedCandidate": ["_get_metadata_from_build"]},
        "pdm.models.python": {"PythonInfo": ["from_path"]},
        "pdm.project": {"Project": ["resolve_interpreter", "get_environment"]},
    }
    places: list[tuple[Any, str]] = []
    for package in ("pdm", "pdm.cli", "pdm.installers", "pdm.models"):
        monkeypatch.setitem(sys.modules, package, SimpleNamespace())
    for module, classes in names.items():
        fake = SimpleNamespace(
            **{name: type(name, (), dict.fromkeys(each, "old")) for name, each in classes.items()}
        )
        monkeypatch.setitem(sys.modules, module, fake)
        places += [(getattr(fake, name), x) for name, each in classes.items() for x in each]
    python = SimpleNamespace(get_sys_config_paths="old")
    environments = SimpleNamespace(
        PythonEnvironment=lambda project: ("env", project), python=python
    )
    monkeypatch.setitem(sys.modules, "pdm.environments", environments)
    through: list[Any] = []
    monkeypatch.setattr(pdm_fetch, "ask_through", through.append)
    preparer = SimpleNamespace(unpack_archive="old")
    monkeypatch.setitem(sys.modules, "unearth", SimpleNamespace(preparer=preparer))
    places += [(python, "get_sys_config_paths"), (preparer, "unpack_archive")]

    known = {pdm_fetch.PYTHON: "info"}
    with pytest.raises(AttributeError, match="build"):
        pdm_fetch.replace_what_runs_code(known)
    candidate = sys.modules["pdm.models.candidates"].PreparedCandidate
    candidate.build = "old"
    pdm_fetch.replace_what_runs_code(known)
    places.append((candidate, "build"))
    assert [name for where, name in places if getattr(where, name) == "old"] == []
    assert through == [transport]
    project = sys.modules["pdm.project"].Project()
    assert (project.resolve_interpreter(), project.get_environment()) == ("info", ("env", project))

    archive = tmp_path / "a-1.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        for name in ("PKG-INFO", "a.py"):
            (tmp_path / name).write_text("x")
            tar.add(tmp_path / name, f"a-1/{name}")
    preparer.unpack_archive(archive, tmp_path / "to", reporter=None)  # type: ignore[operator]
    assert [each.name for each in (tmp_path / "to").iterdir()] == ["PKG-INFO"]


# --- the answers of the index -------------------------------------------------------------------

URL = "https://pypi.org/simple/six/"
JSON = {"Accept": "application/json"}


@pytest.fixture
def cache(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    monkeypatch.setenv("MPILOT_CACHE", str(tmp_path / "pdm"))
    monkeypatch.setenv("MPILOT_ANSWERS", "mine")
    monkeypatch.setattr(index_answers, "known", {})
    return tmp_path / "pdm"


def test_an_answer_is_given_again(cache: Path) -> None:
    import gzip

    page = gzip.compress(b"a page")

    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/moved/"):
            return httpx.Response(302, headers={"Location": URL})
        if request.url.path.endswith("/none/"):
            return httpx.Response(404, content=b"none")
        if request.headers["Accept"] == JSON["Accept"]:
            return httpx.Response(200, headers={"Set-Cookie": "x"}, content=b"json")
        headers = {"Content-Type": "text/html", "Content-Encoding": "gzip", "ETag": "1"}
        return httpx.Response(200, headers=headers, content=page)

    def ask(client: httpx.Client) -> list[tuple[int, bytes]]:
        got = [
            client.get(URL),
            client.get(URL, headers=JSON),
            client.get(f"{URL}moved/", follow_redirects=True),
            client.get(f"{URL}none/"),
        ]
        return [(each.status_code, each.content) for each in got]

    expected = [(200, b"a page"), (200, b"json"), (200, b"a page"), (404, b"none")]
    with httpx.Client(transport=transport(httpx.MockTransport(answer))) as client:
        assert ask(client) == expected
    with httpx.Client(transport=transport()) as client:
        assert ask(client) == expected
        again = client.get(URL)
        assert again.headers["Content-Type"] == "text/html"
        assert "ETag" not in again.headers
        for method, url, headers in (
            ("GET", f"{URL}other/", {}),
            ("GET", URL, {"Range": "bytes=0-1"}),
            ("GET", URL, {"Accept": "x/y"}),
            ("HEAD", URL, {}),
            ("POST", URL, {}),
        ):
            with pytest.raises(httpx.UnsupportedProtocol, match=f"there is no network: {url}"):
                client.request(method, url, headers=headers)


@pytest.mark.parametrize(
    ("method", "status", "headers"),
    [("HEAD", 200, {}), ("GET", 200, {"Range": "bytes=0-1"}), ("GET", 503, {})],
)
def test_other_answers_are_not_kept(
    cache: Path, method: str, status: int, headers: dict[str, str]
) -> None:
    inner = httpx.MockTransport(lambda _: httpx.Response(status, content=b"x"))
    with httpx.Client(transport=transport(inner)) as client:
        assert client.request(method, URL, headers=headers).status_code == status
    assert not cache.exists()


def test_a_download_that_breaks_off_is_not_kept(cache: Path) -> None:
    class Broken(httpx.SyncByteStream):
        def __iter__(self) -> Any:
            yield b"half"
            raise httpx.ReadError("gone")

        def close(self) -> None:
            closed.append(True)

    closed: list[bool] = []
    inner = httpx.MockTransport(lambda _: httpx.Response(200, stream=Broken()))
    with httpx.Client(transport=transport(inner)) as client, pytest.raises(httpx.ReadError):
        client.get(URL)
    assert closed
    assert [*index_answers.folder().iterdir()] == []


def test_every_transport_of_a_client_is_changed(monkeypatch: pytest.MonkeyPatch) -> None:
    """httpx itself makes one for a proxy, which PDM does not know of."""

    class Client(httpx.Client):
        pass

    for name in ("pdm", "pdm.models"):
        monkeypatch.setitem(sys.modules, name, SimpleNamespace())
    fake = SimpleNamespace(PDMPyPIClient=Client)
    monkeypatch.setitem(sys.modules, "pdm.models.session", fake)
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("NO_PROXY", "e.com")
    changed: list[Any] = []

    def change(inner: Any) -> httpx.MockTransport:
        changed.append(inner)
        return httpx.MockTransport(lambda _: httpx.Response(200, content=b"kept"))

    ask_through(change)
    disk = httpx.MockTransport(lambda _: httpx.Response(200, content=b"disk"))
    source = httpx.MockTransport(lambda _: httpx.Response(200, content=b"source"))
    with Client(mounts={"file://": disk, "https://e.com/": source}) as client:
        assert source in changed
        assert disk in client._mounts.values()
        assert disk not in changed
        for url in ("https://e.com/x", "https://files.pythonhosted.org/x", "http://f.com/"):
            assert client.get(url).content == b"kept", url
