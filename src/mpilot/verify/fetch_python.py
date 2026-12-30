"""The fetch of pip (SPEC §9.3), checked with the versions the images have: pip 23.0 to 26.2.

`pip_fetch.py` does it, in the container: it downloads what the install command asks for, and
what the source packages among it need to be built, and runs nothing. The install then builds
and installs from those files (`before`). uv, Poetry and PDM have no fetch yet (P2-22h, P2-22d).

A project of the repository (`-e .`) is there with its build settings and a PKG-INFO that says
what it depends on (`python_metadata.py`), and none of its code.
"""

from __future__ import annotations

import codecs
import itertools
import json
import posixpath
import re
import secrets
import shlex
from collections.abc import Iterator
from functools import partial
from pathlib import Path
from typing import Final
from urllib.parse import unquote

from mpilot.detect.env import EnvDetection
from mpilot.models.artifacts import FileBlob
from mpilot.policy.gate import TreeReader
from mpilot.sandbox.cache import CACHE_MOUNT
from mpilot.verify.fetch import FetchPlan, copy_files, is_archive
from mpilot.verify.python_metadata import Project, read_project

PYPI_HOSTS: Final = frozenset({"pypi.org", "files.pythonhosted.org"})
STORE: Final = f"{CACHE_MOUNT}/pip-files"

#: The repository's files are read on the host (H6), so what reading them may cost is limited.
MAX_REQUIREMENT_FILES: Final = 100
MAX_REQUIREMENT_BYTES: Final = 8 << 20  # all of them together
MAX_PROJECTS: Final = 100
MAX_BUILDS_LENGTH: Final = 60_000  # it is part of an argument, which Linux limits to 128 KiB

_SCRIPT: Final = Path(__file__).with_name("pip_fetch.py").read_text(encoding="utf-8")
_PIP: Final = ("/usr/local/bin/python", "-I", "-c", _SCRIPT)

#: Options of `pip install` that `pip download` has too; and those that make no difference to
#: which files are needed.
_SWITCHES: Final = frozenset({"--pre", "--no-deps", "--prefer-binary", "--require-hashes"})
_VALUES: Final = frozenset({"--no-binary", "--only-binary"})
_IGNORED: Final = frozenset(
    {
        *("-U", "--upgrade", "-q", "--quiet", "-v", "--verbose", "--no-cache-dir", "--no-input"),
        *("--disable-pip-version-check", "--use-pep517", "--no-build-isolation", "--no-compile"),
    }
)
_REFERENCE: Final = re.compile(r"\s*(?:-r|-c|--requirement|--constraint)(?:\s+|=|(?=\w))(\S+)\s*")
#: The byte order marks pip knows; `pip freeze > requirements.txt` in PowerShell writes UTF-16.
_MARKS: Final = (
    (codecs.BOM_UTF8, "utf-8"),
    (codecs.BOM_UTF32_LE, "utf-32-le"),  # before UTF-16, whose mark it begins with
    (codecs.BOM_UTF32_BE, "utf-32-be"),
    (codecs.BOM_UTF16_LE, "utf-16-le"),
    (codecs.BOM_UTF16_BE, "utf-16-be"),
)


def plan_python_fetch(detection: EnvDetection, tree: TreeReader, cmd: str) -> FetchPlan | None:
    """The fetch for the install command `cmd`; None for a package manager that has none yet."""
    python = detection.python
    if detection.profile.package_manager != "pip" or python is None:
        return None
    asked = _read_command(cmd)
    requests = asked or _read_command(python.install_cmd.value) or []
    notes: list[str] = []
    files, lines = _requirement_files(tree, requests, notes)
    projects = _projects(tree, requests, lines, notes)
    for folder, project in projects.items():
        _add_project(files, tree, folder, project)
        where = folder or "the project"
        notes += [f"{where}: could not be read without running it: {it}" for it in project.unread]
    files |= copy_files(
        tree, lambda path, name: is_archive(name) or name.lower().endswith((".whl", ".zip"))
    )
    spec = {
        "requests": requests,
        "builds": _builds(projects, notes),
        "store": STORE,
        "list": f"list-{secrets.token_hex(8)}.html",
    }
    if not asked:
        notes.insert(0, "install_cmd is not a plain pip install: fetched for the detected one")
    return FetchPlan(
        argv=(*_PIP, json.dumps(spec)),
        files=files,
        hosts=PYPI_HOSTS,
        take=(),
        before=(
            f"export PIP_NO_INDEX=true PIP_FIND_LINKS={STORE}/{spec['list']} PIP_RETRIES=0 "
            "PIP_DISABLE_PIP_VERSION_CHECK=true; "
        ),
        from_git=partial(_from_git, lines, projects),
        notes=tuple(notes[:10]),
    )


# --- the install command -------------------------------------------------------------------------


def _read_command(cmd: str) -> list[list[str]] | None:
    """The arguments for `pip download` of every `pip install` in `cmd`, or None if it does
    something else (but making the virtual environment) or has an unknown option."""
    try:
        words = shlex.split(cmd)
    except ValueError:
        return None
    requests: list[list[str]] = []
    while words:
        end = words.index("&&") if "&&" in words else len(words)
        step, words = words[:end], words[end + 1 :]
        if len(step) == 4 and _is_python(step[0]) and step[1:3] == ["-m", "venv"]:
            continue
        if len(step) > 2 and _is_python(step[0]) and step[1:3] == ["-m", "pip"]:
            step = step[2:]
        if len(step) < 2 or posixpath.basename(step[0]) not in ("pip", "pip3"):
            return None
        request = _read_install(step[1:])
        if request is None:
            return None
        requests.append(request)
    return requests or None


def _is_python(word: str) -> bool:
    return re.fullmatch(r"python3?(?:\.\d+)?", posixpath.basename(word)) is not None


def _read_install(words: list[str]) -> list[str] | None:
    options: list[str] = []
    packages: list[str] = []
    if words[0] != "install":
        return None
    rest = iter(words[1:])
    for word in rest:
        name, equals, value = word.partition("=")
        if word in _IGNORED:
            continue
        if word in _SWITCHES:
            options.append(word)
        elif word in ("-r", "-c", "--requirement", "--constraint"):
            options += [word, next(rest, "")]
        elif word in ("-e", "--editable"):
            packages.append(next(rest, ""))
        elif name in _VALUES:
            options.append(f"{name}={value if equals else next(rest, '')}")
        elif word.startswith("-") or not re.fullmatch(r"[\w.\[\],=<>!~/ -]+", word):
            return None
        else:
            packages.append(word)
    if "" in (*options, *packages) or not (
        packages or "-r" in options or "--requirement" in options
    ):
        return None
    return [*options, "--", *packages]


# --- the clean copy ------------------------------------------------------------------------------


def _requirement_files(
    tree: TreeReader, requests: list[list[str]], notes: list[str]
) -> tuple[dict[str, FileBlob], list[str]]:
    """The files named by `-r` and `-c`, and those they name in turn, with all their lines."""
    todo = [
        value
        for request in requests
        for option, value in itertools.pairwise(request)
        if option in ("-r", "-c", "--requirement", "--constraint")
    ]
    files: dict[str, FileBlob] = {}
    found: list[str] = []
    left = MAX_REQUIREMENT_BYTES
    paths = tree.paths()
    while todo:
        path = posixpath.normpath(todo.pop())
        if path in files or path not in paths:
            continue
        if len(files) >= MAX_REQUIREMENT_FILES:
            notes.append("not all requirements files were read, there are too many")
            break
        data = tree.read_bytes(path, left)
        if data is None:
            notes.append(f"{path[:200]}: not read, it is a link or too large")
            continue
        left -= len(data)
        files[path] = FileBlob(mode="100644", data=data)
        lines = dict.fromkeys(_decode(data).splitlines())
        found += lines
        for line in lines:
            if match := _REFERENCE.match(line):
                todo.append(posixpath.join(posixpath.dirname(path), match[1]))
    return files, found


def _decode(data: bytes) -> str:
    for mark, encoding in _MARKS:
        if data.startswith(mark):
            return data[len(mark) :].decode(encoding, "replace")
    return data.decode(errors="replace")


def _projects(
    tree: TreeReader, requests: list[list[str]], lines: list[str], notes: list[str]
) -> dict[str, Project]:
    """The projects of the repository that are installed (`-e .`, `./libs/a[dev]`), by folder.
    pip takes a path from the folder it runs in, in a requirements file too."""
    named = [word for request in requests for word in request[request.index("--") + 1 :]]
    paths = tree.paths()
    projects: dict[str, Project] = {}
    for folder in dict.fromkeys(_folder(each) for each in itertools.chain(named, lines)):
        if folder is not None and not paths.isdisjoint(
            posixpath.join(folder, name) for name in ("pyproject.toml", "setup.py")
        ):
            if len(projects) >= MAX_PROJECTS:
                notes.append(f"{folder[:200]}: not read, too many projects are installed")
                break
            projects[folder] = read_project(tree, folder)
    return projects


def _folder(line: str) -> str | None:
    """The folder a line of a requirements file installs, if it names one: `-e ./a[x]  # why`,
    `file:./a#egg=a` and `a @ file:./a` are all `a`."""
    line = re.split(r"\s[#;]", line, maxsplit=1)[0].strip()
    line = re.sub(r"^(?:-e|--editable)(?:\s+|=)", "", line)
    url = line.partition("@")[2].strip()
    if url.startswith("file:"):
        line = url
    if line.startswith("file:"):
        line = unquote(line[5:].partition("#")[0])
    if line.endswith("]"):
        line = line.rpartition("[")[0]
    if not line:
        return None
    folder = posixpath.normpath(line)
    return "" if folder == "." else folder


def _builds(projects: dict[str, Project], notes: list[str]) -> list[list[str]]:
    builds: list[list[str]] = []
    for each in projects.values():
        if each.build_requires and each.build_requires not in builds:
            builds.append(each.build_requires)
            if len(json.dumps(builds)) > MAX_BUILDS_LENGTH:
                notes.append("`setup_requires` is too long, not all of it was fetched")
                return builds[:-1]
    return builds


def _add_project(
    files: dict[str, FileBlob], tree: TreeReader, folder: str, project: Project
) -> None:
    files[posixpath.join(folder, "PKG-INFO")] = FileBlob(mode="100644", data=project.pkg_info())
    settings = posixpath.join(folder, "pyproject.toml")
    text = tree.read_text(settings)
    if text is not None:
        files[settings] = FileBlob(mode="100644", data=text.encode())
    if posixpath.join(folder, "setup.py") in tree.paths():  # pip looks whether there is one
        files[posixpath.join(folder, "setup.py")] = FileBlob(mode="100644", data=b"")


# --- packages from git ---------------------------------------------------------------------------


def _from_git(lines: list[str], projects: dict[str, Project]) -> Iterator[str]:
    asked = [line for line in lines if not line.lstrip().startswith("#")]
    for project in projects.values():
        asked += [*project.requires, *(each for more in project.extras.values() for each in more)]
    for line in asked:
        before, found, url = line.partition("git+")
        if found and url[:1].strip():
            name = before.rstrip().removesuffix("@").partition("[")[0].strip()
            egg = re.search(r"[#&]egg=([\w.-]+)", url)
            if "@" in before and re.fullmatch(r"[\w.-]+", name):
                yield name
            else:
                yield egg[1] if egg else line.strip()[:80]
