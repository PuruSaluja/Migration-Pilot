"""P2-22h (SPEC §9.3): the plan for the fetch of uv, and the script that carries it out. What uv
then does is `test_fetch_uv_docker.py`."""

from __future__ import annotations

import ast
import datetime
import json
import re
import subprocess
import time
import tomllib
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

import pytest
from test_fetch_pip import TESTS, tree_of

from mpilot.detect.env import DetectOverrides, detect_env
from mpilot.verify import uv_fetch
from mpilot.verify.fetch import PYPI_HOSTS, FetchPlan
from mpilot.verify.fetch_uv import _ADDED_TO, _BEFORE, _SCRIPTS, _read_command, plan_uv_fetch
from mpilot.verify.python_metadata import MAX_PYPROJECT
from mpilot.verify.toml_text import toml_blob

ROOT = '[project]\nname = "root"\nversion = "1"\n'


def planned(
    files: Mapping[str, str | bytes], cmd: str | None = None, *, update_lock: bool = False
) -> FetchPlan:
    data = {k: v.encode() if isinstance(v, str) else v for k, v in files.items()}
    tree = tree_of({**TESTS, "uv.lock": b"", **data})
    user = DetectOverrides(install_cmd=cmd)
    env = detect_env(tree, image_ref=lambda tag: f"{tag}@sha256:{'0' * 64}", user=user)
    plan = plan_uv_fetch(env, tree, env.profile.install_cmd, update_lock)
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
    plan = planned({"pyproject.toml": ROOT, "uv.lock": b"locked"})
    assert plan.files.keys() == {"pyproject.toml", "uv.lock"}
    assert plan.files["uv.lock"].data == b"locked"
    assert (plan.hosts, plan.take, plan.notes) == (PYPI_HOSTS, (), ())
    assert plan.before == _BEFORE
    assert "UV_OFFLINE=true" in plan.before
    assert spec_of(plan) == {
        "lock": False,
        "options": [],
        "later": [],
        "config": "pyproject.toml",
        "key": "tool.uv.dependency-metadata",
        "unversioned": [],
    }
    assert [name for name, _ in json.loads(plan.argv[-2])] == [
        "mpilot.verify.pip_fetch",
        "mpilot.verify.uv_fetch",
    ]


def test_a_new_lockfile() -> None:
    plan = planned({"pyproject.toml": ROOT}, update_lock=True)
    assert (spec_of(plan)["lock"], plan.take) == (True, ("uv.lock",))
    assert "uv.lock" in plan.files  # uv keeps the versions in it
    tree = tree_of({**TESTS, "pyproject.toml": (ROOT + "[tool.uv]\n").encode()})
    env = detect_env(tree, image_ref=lambda tag: f"{tag}@sha256:{'0' * 64}")
    first = plan_uv_fetch(env, tree, env.profile.install_cmd, False)
    assert first is not None
    assert (spec_of(first)["lock"], first.take) == (True, ("uv.lock",))


def test_other_tools_are_not_uvs() -> None:
    tree = tree_of({**TESTS, "requirements.txt": b"six\n"})
    env = detect_env(tree, image_ref=lambda tag: f"{tag}@sha256:{'0' * 64}")
    assert plan_uv_fetch(env, tree, env.profile.install_cmd, False) is None


def test_the_clean_copy_has_the_projects_and_no_code() -> None:
    files = {
        "pyproject.toml": ROOT
        + """dependencies = ["a", "b", "c"]
readme = "README.md"
scripts = {x = "root:main"}
[build-system]
requires = ["hatchling"]
build-backend = "backend"
backend-path = ["."]
[dependency-groups]
dev = ["pytest", {include-group = "more"}]
more = ["ruff"]
[tool.uv]
cache-dir = "elsewhere"
keyring-provider = "subprocess"
python-preference = "managed"
constraint-dependencies = ["six<2"]
default-groups = []
[tool.uv.workspace]
members = ["libs/*", "tools/one"]
[tool.uv.sources]
b = { workspace = true }
c = [{ path = "other/c", marker = "x" }, { index = "i" }]
[[tool.uv.index]]
name = "i"
url = "https://e.com"
[tool.black]
x = 1
""",
        "libs/b/pyproject.toml": '[project]\nname = "B_b"\ndynamic = ["version", "dependencies"]\n'
        "[tool.setuptools.dynamic]\ndependencies = {file = 'r.txt'}\nversion = {attr = 'b.V'}\n",
        "libs/b/r.txt": "six\n",
        "libs/b/b.py": "secret",
        "tools/one/pyproject.toml": "[project]\nname = 'one'\nversion = '2'\n",
        "tools/two/pyproject.toml": "[project]\nname = 'two'\nversion = '2'\n",
        "other/c/setup.py": "setup(name='c', version='3', install_requires=['x'], "
        "setup_requires=['cffi'], extras_require={'e': ['y'], 'e:os_name==\"nt\"': ['z']})",
        "vendor/v-1.0-py3-none-any.whl": b"\0",
        "app.py": "secret",
    }
    plan = planned(files)
    names = ("", "libs/b/", "tools/one/", "other/c/")
    assert plan.files.keys() == {
        *("uv.lock", "vendor/v-1.0-py3-none-any.whl"),
        *(f"{name}pyproject.toml" for name in names),
    }
    root = settings(plan)
    assert root["project"] == {
        "name": "root",
        "version": "1",
        "dependencies": ["a", "b", "c"],
    }
    assert root["build-system"] == {"requires": ["hatchling"], "build-backend": "backend"}
    assert root["dependency-groups"]["dev"] == ["pytest", {"include-group": "more"}]
    assert root["tool"].keys() == {"uv"}
    assert root["tool"]["uv"] == {
        "constraint-dependencies": ["six<2"],
        "default-groups": [],
        "workspace": {"members": ["libs/*", "tools/one"]},
        "sources": {
            "b": {"workspace": True},
            "c": [{"path": "other/c", "marker": "x"}, {"index": "i"}],
        },
        "index": [{"name": "i", "url": "https://e.com"}],
    }
    # A version only the build knows is not in the lockfile; the rest is read.
    b = {"name": "B_b", "version": "9999", "dependencies": ["six"]}
    assert settings(plan, "libs/b/pyproject.toml")["project"] == b
    assert spec_of(plan)["unversioned"] == ["b-b"]
    assert settings(plan, "other/c/pyproject.toml")["project"] == {
        "name": "c",
        "version": "3",
        "dependencies": ["x"],
        "optional-dependencies": {"e": ["y", 'z ; (os_name=="nt")']},
    }
    assert spec_of(plan)["later"] == [["cffi"]]
    assert plan.notes == ()


def test_uv_toml_takes_the_place_of_the_settings() -> None:
    text = "cache-dir = 'x'\nindex-url = 'https://e.com'\nexclude-newer = 2026-01-02T03:04:05Z\n"
    plan = planned({"pyproject.toml": ROOT, "uv.toml": text})
    assert settings(plan, "uv.toml") == {
        "index-url": "https://e.com",
        "exclude-newer": datetime.datetime(2026, 1, 2, 3, 4, 5, tzinfo=datetime.UTC),
    }
    assert (spec_of(plan)["config"], spec_of(plan)["key"]) == ("uv.toml", "dependency-metadata")


def test_a_version_the_build_works_out_is_made_up_even_if_it_can_be_read() -> None:
    text = "[project]\nname = 'root'\ndynamic = ['version']\n"
    plan = planned({"pyproject.toml": text, "setup.cfg": "[metadata]\nversion = 5\n"})
    assert settings(plan)["project"]["version"] == "9999"
    assert spec_of(plan)["unversioned"] == ["root"]


def test_a_version_that_looks_made_up_is_kept() -> None:
    plan = planned({"pyproject.toml": ROOT.replace('"1"', '"9999"')})
    assert spec_of(plan)["unversioned"] == []


def test_two_stars_in_a_workspace_are_any_number_of_folders() -> None:
    files = {
        "pyproject.toml": ROOT + "[tool.uv.workspace]\nmembers = ['p/**/*', 'q/**']\n",
        **{f"{name}/pyproject.toml": ROOT for name in ("p/a", "p/a/b", "q/c/d", "r/e")},
    }
    names = {name.rpartition("/")[0] for name in planned(files).files}
    assert names == {"", "p/a", "p/a/b", "q/c/d"}


def test_one_star_is_one_folder() -> None:
    """Else the test projects of the first member use up the limit."""
    files = {
        "pyproject.toml": ROOT + "[tool.uv.workspace]\nmembers = ['p/*']\n",
        **{f"p/{name}/pyproject.toml": ROOT for name in ("a", "b")},
        **{f"p/a/tests/{n}/pyproject.toml": ROOT for n in range(120)},
    }
    plan = planned(files)
    names = {name.rpartition("/")[0] for name in plan.files}
    assert names == {"", "p/a", "p/b"}
    assert plan.notes == ()


def test_a_number_too_long_to_write_is_said() -> None:
    long = "0x" + "f" * 4000
    for text in (
        ROOT + f"[tool.uv]\nresolution = {long}\n",
        f"[project]\nname = {long}\nversion = {long}\ndynamic = ['version']\n",
    ):
        notes = planned({"pyproject.toml": text}).notes
        assert "the settings have a number that is too large" in notes


def test_the_root_of_a_workspace_need_not_be_a_project() -> None:
    plan = planned({"pyproject.toml": "[tool.uv.workspace]\nmembers = ['a']\n"})
    assert settings(plan) == {"tool": {"uv": {"workspace": {"members": ["a"]}}}}


def test_what_cannot_be_read_is_said() -> None:
    dynamic = ROOT.replace('version = "1"', 'dynamic = ["version", "dependencies"]')
    plan = planned({"pyproject.toml": dynamic, "setup.py": "setup(install_requires=f())"})
    assert plan.notes == (
        "the project: could not be read without running it: "
        "the dependencies of pyproject.toml are `dynamic`",
        "the project: could not be read without running it: `install_requires` in setup.py",
    )
    plan = planned({"pyproject.toml": ROOT, "uv.toml": "x = ["})
    assert plan.notes == ("uv.toml, it is not valid TOML",)
    plan = planned({"pyproject.toml": ROOT}, cmd="make install")
    assert plan.notes == ("install_cmd is not a plain `uv sync`: fetched for the detected one",)


def test_packages_from_git_are_named() -> None:
    text = (
        ROOT
        + """dependencies = ["a @ git+https://e.com/a", "b"]
[dependency-groups]
dev = ["d @ git+https://e.com/d", {include-group = "x"}]
[tool.uv.sources]
b = { git = "https://e.com/b" }
c = [{ git = "https://e.com/c", marker = "x" }]
legit = { index = "git" }
[tool.uv]
dev-dependencies = ["e @ git+https://e.com/e"]
override-dependencies = ["f @ git+https://e.com/f"]
"""
    )
    assert sorted(planned({"pyproject.toml": text}).from_git()) == ["a", "b", "c", "d", "e", "f"]


@pytest.mark.parametrize(
    ("cmd", "expected"),
    [
        ("uv sync", []),
        ("uv sync --frozen --all-extras -q --no-dev", ["--all-extras", "--no-dev"]),
        ("uv sync --extra a --group=b", ["--extra=a", "--group=b"]),
        ("uv lock && uv venv && uv sync --locked", []),
        ("uv lock", None),
        ("uv sync && uv sync", None),
        ("uv sync && make", None),
        ("uv sync --extra", None),
        ("uv sync --extra --all-extras", None),
        ("uv sync --no-cache", None),
        ("uv sync --index-url x", None),
        ("uv pip install -r a.txt", None),
        ("uv sync 'x", None),
        ("", None),
    ],
)
def test_what_an_install_command_asks_for(cmd: str, expected: list[str] | None) -> None:
    assert _read_command(cmd) == expected


def test_settings_are_written_as_they_were_read() -> None:
    text = r"""
"a b" = "q\"\\\n\u007fé😀\u0001"
n = [1, 2.5, true, false, -3, inf]
d = [1979-05-27, 07:32:00, 1979-05-27T07:32:00]
t = {x = [{y = {z = []}}, {}], "é" = ""}
dependency-metadata = []
[mixed]
b = 1
a.x.y = 1
c = 1
d.z = []
[sub."x.y"]
k = 1
[[sub.dependency-metadata]]
name = "a"
[[sub.dependency-metadata]]
name = "b"
"""
    table = tomllib.loads(text)
    notes: list[str] = []
    written = toml_blob(table, notes, _ADDED_TO).data.decode()
    del table["dependency-metadata"]  # an empty list could not be added to
    assert tomllib.loads(written) == table
    assert [*tomllib.loads(written)["mixed"]] == ["b", "a", "c", "d"]
    more = tomllib.loads(written + "\n[[sub.dependency-metadata]]\nname = 'c'\n")
    assert [each["name"] for each in more["sub"]["dependency-metadata"]] == ["a", "b", "c"]
    assert notes == []


@pytest.mark.parametrize(
    ("files", "note"),
    [
        ({"pyproject.toml": ROOT + f"[tool.uv.sources]\n{'.'.join('a' * 2000)} = 1\n"}, "deeply"),
        ({"pyproject.toml": "#" * (MAX_PYPROJECT + 1)}, "too large"),
        (
            {
                "pyproject.toml": ROOT
                + f"[tool.uv.workspace]\nmembers = {[f'{"*a" * 50}{n}' for n in range(3000)]}\n",
                **{f"{'a' * 90}{n}/pyproject.toml": "" for n in range(3000)},
            },
            "more than 50 patterns",
        ),
        (
            {
                "pyproject.toml": ROOT + "[tool.uv.workspace]\nmembers = ['*']\n",
                **{f"p{n}/pyproject.toml": ROOT for n in range(3000)},
            },
            "too many projects",
        ),
    ],
)
def test_a_repository_costs_little_to_read(files: dict[str, str], note: str) -> None:
    started = time.monotonic()
    notes = planned(files).notes
    assert any(note in each for each in notes), notes
    assert time.monotonic() - started < 5


def test_the_install_gets_a_copy_of_the_cache_that_goes_away(tmp_path: Path) -> None:
    cache, tmp = tmp_path / "cache", tmp_path / "tmp"
    tmp.mkdir()

    def installing(cmd: str) -> subprocess.CompletedProcess[str]:
        script = _BEFORE.replace("/cache/uv", str(cache)) + cmd
        return subprocess.run(  # noqa: S603  (fixed argv, test only)
            ["/bin/sh", "-c", script],
            env={"PATH": "/usr/bin:/bin", "TMPDIR": str(tmp)},
            capture_output=True,
            text=True,
            check=False,
        )

    got = installing("echo installed")  # there is no cache
    assert (got.returncode, got.stdout) == (1, "")
    assert "[mpilot] the package cache cannot be copied" in got.stderr
    assert list(tmp.iterdir()) == []

    for name in ("archive-v0/x/a.py", "simple-v2/$(touch oops)", "builds-v0/b"):
        (cache / name).parent.mkdir(parents=True)
        (cache / name).write_text("one")
    got = installing(
        'cd "$UV_CACHE_DIR" && test -L archive-v0/x/a.py && test ! -L archive-v0/x && '
        'test ! -e builds-v0 && echo two > "simple-v2/$(ls simple-v2)" && cat simple-v2/* && exit 3'
    )
    assert (got.returncode, got.stdout) == (3, "two\n")
    assert (cache / "simple-v2/$(touch oops)").read_text() == "one"
    assert list(tmp.iterdir()) == []


# --- the script that runs in the container -------------------------------------------------------


def test_the_scripts_are_for_python_3_9() -> None:
    for _, text in _SCRIPTS:
        ast.parse(text, feature_version=(3, 9))
    assert len(json.dumps(_SCRIPTS)) < 100_000  # one argument: Linux allows 128 KiB


def refused(package: str, *inner: str) -> str:
    """What uv 0.13.9 prints."""
    nested = "".join(
        f"  cause: Failed to install requirements from `build-system.requires`\n"
        f"  cause: Failed to build `{each}`\n"
        for each in inner
    )
    return (
        f"   Building {package}\nerror: Failed to build `{package}`\n{nested}"
        "  cause: Failed to run `/cache/uv/builds-v0/.tmp1/bin/python`\n"
        "  cause: Permission denied (os error 13)\n"
    )


def test_where_uv_stopped() -> None:
    assert uv_fetch.stopped_at(refused("six==1.0")) == ["six==1.0"]
    assert uv_fetch.stopped_at(refused("a @ file:///x")) == ["a @ file:///x"]
    assert uv_fetch.stopped_at(refused("a==1", "b==2")) == ["a==1", "b==2"]
    other = "error: Failed to build `a==1`\n  cause: Failed to resolve requirements\n"
    assert uv_fetch.stopped_at(other) == []
    # uv builds this one itself, and the code is not there.
    own = "error: Failed to build `root @ file:///x`\n"
    own += "  cause: Expected a Python module at: src/root/__init__.py\n"
    assert uv_fetch.stopped_at(own) == ["root @ file:///x"]
    assert uv_fetch.stopped_at(own.replace("root @ file:///x", "root==1.0")) == []
    assert uv_fetch.stopped_at(own.replace("Expected a Python module", "No such version")) == []


Answer = Callable[[tuple[str, ...]], tuple[int, str]]


def answering(monkeypatch: pytest.MonkeyPatch, answer: Answer) -> list[tuple[str, ...]]:
    calls: list[tuple[str, ...]] = []

    def uv(_program: int, *args: str, **env: str) -> tuple[int, str]:
        calls.append((*args, *env.values()))
        return answer(args)

    monkeypatch.setattr(uv_fetch, "uv", uv)
    return calls


SPEC: dict[str, Any] = {
    "lock": True,
    "options": ["--extra=x"],
    "later": [["cffi"]],
    "config": "pyproject.toml",
    "key": "tool.uv.dependency-metadata",
    "unversioned": ["member"],
}


def test_the_download_goes_on_without_what_cannot_be_built(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    builds = ["a @ file:///w", "b==1", "c==2"]

    def answer(args: tuple[str, ...]) -> tuple[int, str]:
        if args[0] == "pip":
            return int("cffi" in args), "no cffi"
        left = [x for x in builds if f"--no-install-package={x[0]}" not in args]
        return (1, refused(left[0], *["d==4"] * (left[0][0] == "c"))) if left else (0, "all done")

    calls = answering(monkeypatch, answer)
    assert uv_fetch.download(3, SPEC) == 0
    syncs = [call for call in calls if call[0] == "sync"]
    assert [call[:3] for call in syncs] == [("sync", "--frozen", "--extra=x")] * 4
    assert len({call[-1] for call in syncs}) == 4  # an environment of its own each time
    later = [call[-1] for call in calls if call[0] == "pip"]
    assert later == ["wheel", "editables", "cffi"]
    said = capsys.readouterr().err
    assert "all done" in said
    assert "c may not install: to build it, d==4 is built first" in said
    assert "not downloaded, a build may need it: cffi" in said


def test_other_failures_end_the_download(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = answering(monkeypatch, lambda args: (2, "error: no such package"))
    assert uv_fetch.download(3, SPEC) == 2
    assert len(calls) == 1
    calls = answering(monkeypatch, lambda args: (1, refused("a==1")))  # leaving it out did not help
    assert uv_fetch.download(3, SPEC) == 1
    assert len(calls) == 2
    calls = answering(monkeypatch, lambda args: (0, ""))
    assert uv_fetch.download(3, SPEC) == 0
    assert len(calls) == 1  # nothing is built, so nothing more is needed


LOCKED = """version = 1
requires-python = ">=3.12"

[manifest]
members = [
    "member",
]
{told}
[[package]]
name = "a"
version = "9999"
source = {{ registry = "https://pypi.org/simple" }}

[[package]]
name = "member"
{version}source = {{ editable = "libs/member" }}

[package.metadata]
requires-dist = [{{ name = "a" }}]
"""
OURS = '\n[[manifest.dependency-metadata]]\nname = "a"\nversion = "9999"\nrequires-dist = ["x"]\n'
THEIRS = '\n[[manifest.dependency-metadata]]\nname = "b"\nversion = "2"\n'


def test_the_lockfile_has_no_marks() -> None:
    text = LOCKED.format(told=OURS + THEIRS, version='version = "9999"\n')
    expected = LOCKED.format(told=THEIRS, version="")
    assert uv_fetch.without_marks(text, {"a==9999"}, {"member"}) == expected
    assert uv_fetch.without_marks(expected, {"a==9999"}, {"member"}) == expected
    assert uv_fetch.without_marks(text, set(), set()) == text
    # A package from an index keeps its version, whatever a project is called.
    assert uv_fetch.without_marks(text, set(), {"a"}) == text


def test_uv_is_told_what_a_source_package_was_published_with(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("UV_CACHE_DIR", str(tmp_path / "uv"))
    monkeypatch.chdir(tmp_path)
    source = tmp_path / "uv/sdists-v11/index/abc/a/9999/rev/src"
    source.mkdir(parents=True)
    info = "Name: a\nVersion: 9999\nRequires-Python: >=3.8\nProvides-Extra: x\n"
    info += "Requires-Dist: b>=1; python_version < '😀'\n"
    (source / "PKG-INFO").write_text(info, encoding="utf-8")
    config = tmp_path / "pyproject.toml"
    config.write_text(ROOT)
    lock = tmp_path / "uv.lock"

    def answer(args: tuple[str, ...]) -> tuple[int, str]:
        if args[0] == "cache":
            return 0, ""
        told = tomllib.loads(config.read_text()).get("tool", {})
        if not told:
            return 1, refused("a==9999")
        lock.write_text(LOCKED.format(told=OURS, version='version = "9999"\n'))
        return 0, ""

    answering(monkeypatch, answer)
    assert uv_fetch.lock(3, SPEC) == 0
    assert tomllib.loads(config.read_text())["tool"]["uv"]["dependency-metadata"] == [
        {
            "name": "a",
            "version": "9999",
            "requires-dist": ["b>=1; python_version < '😀'"],
            "requires-python": ">=3.8",
            "provides-extra": ["x"],
        }
    ]
    assert lock.read_text() == LOCKED.format(told="", version="")

    for unknown in ("b==1", "a @ file:///w", "a==9999"):  # the last one was told already
        config.write_text(ROOT)
        calls = answering(
            monkeypatch,
            lambda args, package=unknown: (0, "") if args[0] == "cache" else (1, refused(package)),
        )
        assert uv_fetch.lock(3, SPEC) == 1
        assert len([x for x in calls if x[0] == "lock"]) == (2 if unknown == "a==9999" else 1)


WARNING = "warning: Failed to parse `pyproject.toml` during settings discovery:\n  TOML ...\n"


def test_uv_is_told_only_what_it_can_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("UV_CACHE_DIR", str(tmp_path / "uv"))
    source = tmp_path / "uv/sdists-v11/pypi/a/1/rev/src"
    source.mkdir(parents=True)

    def answer(args: tuple[str, ...]) -> tuple[int, str]:
        assert args[:2] == ("cache", "dir")
        text = Path(args[2].partition("=")[2], "pyproject.toml").read_text()
        bad = re.search(r"[<>]=?\s*[\d.]+\*|a b|\?|\d[<>]|>dev", text)
        return 0, WARNING if bad else ""

    answering(monkeypatch, answer)
    info = "Requires-Python: >=3.6.*\nProvides-Extra: a b\nProvides-Extra: x\n"
    info += "Requires-Dist: b (>=0.5.*)\nRequires-Dist: c\nRequires-Dist: d>1<2\n"
    (source / "PKG-INFO").write_text(info)
    known = uv_fetch.metadata(3, "a==1")
    assert known is not None
    assert tomllib.loads(known) == {
        "name": "a",
        "version": "1",
        "requires-dist": ["b (>=0.5)", "c", "d>1,<2"],
        "requires-python": ">=3.6",
        "provides-extra": ["x"],
    }
    (source / "PKG-INFO").write_text("Requires-Python: ?\nRequires-Dist: c\n")
    known = uv_fetch.metadata(3, "a==1")
    assert known is not None
    assert "requires-python" not in tomllib.loads(known)
    (source / "PKG-INFO").write_text("Requires-Dist: c?\n")
    assert uv_fetch.metadata(3, "a==1") is None
    assert "a==1 asks for 'c?', which uv cannot read" in capsys.readouterr().err

    started = time.monotonic()
    (source / "PKG-INFO").write_text(f"Requires-Dist: c?{'1' * 100_000}\n")
    assert uv_fetch.metadata(3, "a==1") is None
    (source / "PKG-INFO").write_text("Requires-Dist: c?\n" * 5000)
    assert uv_fetch.metadata(3, "a==1") is None
    assert "too many requirements" in capsys.readouterr().err
    assert time.monotonic() - started < 5


def test_a_lockfile_made_without_the_settings_is_not_used(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(uv_fetch, "metadata", lambda *_args: "name = 'a'\n")
    answers = iter([(1, refused("a==1")), (0, WARNING)])
    answering(monkeypatch, lambda args: next(answers))
    assert uv_fetch.lock(3, SPEC) == 1


def test_uv_starts_only_after_programs_are_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    done: list[str] = []

    def answer(args: tuple[str, ...]) -> tuple[int, str]:
        done.append(args[0])
        return 0, ""

    calls = answering(monkeypatch, answer)
    monkeypatch.setenv("UV_PYTHON", "/image/python")
    monkeypatch.setattr(uv_fetch, "PROGRAM", "/dev/null")
    monkeypatch.setattr(
        uv_fetch, "refuse_programs", lambda *, by_handle: done.append(f"refused {by_handle}")
    )
    assert uv_fetch.main({**SPEC, "lock": False}) == 0
    assert done == ["python", "refused True", "sync"]
    assert calls[0][:3] == ("python", "find", "/image/python")


def test_the_output_and_the_exit_code_of_uv(tmp_path: Path) -> None:
    program = Path("/bin/sh").open("rb")  # noqa: SIM115
    code, output = uv_fetch.uv(program.fileno(), "-c", 'echo "$X"; echo b >&2; exit 3', X="a")
    program.close()
    assert (code, output) == (3, "a\nb\n")
