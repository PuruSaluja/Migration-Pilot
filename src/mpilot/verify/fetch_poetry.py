"""The fetch of Poetry (SPEC §9.3), checked with the version the images have: Poetry 2.2.1.

`poetry_fetch.py` does it, in the container. Its clean copy has the lockfile and, for the root and
each folder it depends on by `path`, a pyproject.toml of ours with what the project depends on and
where packages come from. All code, and the settings that do not say which packages to get, stay
out.

The install runs offline on a throwaway copy of Poetry's cache, made of links to the files: Poetry
writes there. Its command `poetry` is `poetry_offline.py`, which starts the Poetry of the image.
"""

from __future__ import annotations

import json
import posixpath
import re
import secrets
import shlex
from collections import deque
from collections.abc import Iterator, Mapping
from functools import partial
from typing import Any, Final

from packaging.specifiers import InvalidSpecifier, SpecifierSet

from mpilot.detect.env import EnvDetection
from mpilot.models.artifacts import FileBlob
from mpilot.policy.gate import TreeReader
from mpilot.sandbox.cache import CACHE_ENV
from mpilot.verify.fetch import LOADER, PYPI_HOSTS, FetchPlan, copy_files, is_package, scripts
from mpilot.verify.fetch_python import MAX_PROJECTS, builds_of, from_git
from mpilot.verify.python_metadata import Project, read_or_note, read_project, table_in
from mpilot.verify.toml_text import toml_blob

LOCK: Final = "poetry.lock"
MAX_SCRIPTS_LENGTH: Final = 20_000  # part of the same argument as `MAX_BUILDS_LENGTH`
MAX_MANIFESTS: Final = 1024 * 1024  # all pyproject.toml together
_PYTHON: Final = "/opt/tools/poetry/bin/python"
_SCRIPTS: Final = scripts("pip_fetch", "poetry_offline", "poetry_fetch")
_POETRY: Final = (_PYTHON, "-I", "-c", LOADER, json.dumps(_SCRIPTS))
#: A keyring is somebody's program, and has nothing for us.
_FETCH: Final = ("/usr/bin/env", "POETRY_KEYRING_ENABLED=false")

[(_, _OFFLINE)] = scripts("poetry_offline")
_CACHE: Final = CACHE_ENV["POETRY_CACHE_DIR"]
#: Another environment than `.venv` would be in the throwaway copy.
_BEFORE: Final = (
    "{ mpilot_poetry=$(mktemp -d) && trap 'rm -rf \"$mpilot_poetry\"' EXIT && "
    f'cp -rs {_CACHE} "$mpilot_poetry/cache" && '
    f'printf %s {shlex.quote(_OFFLINE)} > "$mpilot_poetry/poetry" && '
    'export POETRY_CACHE_DIR="$mpilot_poetry/cache" POETRY_VIRTUALENVS_IN_PROJECT=true; } || '
    '{ echo "[mpilot] the package cache cannot be copied" >&2; exit 1; }; '
    f'poetry() {{ {_PYTHON} -I "$mpilot_poetry/poetry" "$@"; }}; '
)

#: Options of `poetry install` that say what is installed; and those that make no difference to
#: that, or that this fetch always has.
_SWITCHES: Final = frozenset({"--all-extras", "--all-groups", "--no-directory"})
_VALUES: Final = {"--extras": "--extras", "-E": "--extras"} | {
    name: name for name in ("--with", "--without", "--only")
}
_IGNORED: Final = frozenset(
    {
        *("--compile", "--no-ansi", "--no-interaction", "--no-root", "--quiet", "--sync"),
        *("--verbose", "-n", "-q", "-v", "-vv", "-vvv"),
    }
)
#: Settings of Poetry given in front of the command that say where, not what.
_WHERE: Final = re.compile(r"POETRY_VIRTUALENVS_(?:IN_PROJECT|CREATE)=\w+")

_PROJECT: Final = (
    *("name", "version", "description", "requires-python", "dependencies"),
    *("optional-dependencies", "dynamic"),
)
#: `[tool.poetry]`. The rest is about building the project, and `build` names a script of it.
_SETTINGS: Final = (
    *("name", "version", "description", "authors", "package-mode", "requires-poetry"),
    *("requires-plugins", "dependencies", "dev-dependencies", "group", "extras", "source"),
)
#: poetry.toml. The rest can move the cache or the environment, or has credentials.
_INSTALLER: Final = ("no-binary", "only-binary", "re-resolve")


def plan_poetry_fetch(
    detection: EnvDetection, tree: TreeReader, cmd: str, update_lock: bool
) -> FetchPlan | None:
    """The fetch for the install command `cmd`; None if that is not Poetry's."""
    python = detection.python
    if detection.profile.package_manager != "poetry" or python is None:
        return None
    asked = _read_command(cmd)
    options = asked if asked is not None else _read_command(python.install_cmd.value) or []
    notes: list[str] = []
    if asked is None:
        notes.append("install_cmd is not a plain `poetry install`: fetched for the detected one")

    settings, projects, scripted = _projects(tree, notes)
    files: dict[str, FileBlob] = {}
    for folder, table in settings.items():
        files[posixpath.join(folder, "pyproject.toml")] = toml_blob(table, notes)
        if folder in projects:
            info = projects[folder].pkg_info() + _requires_python(table)
            files[posixpath.join(folder, "PKG-INFO")] = FileBlob(mode="100644", data=info)
    installer = table_in(read_or_note(tree, "poetry.toml", notes), "installer")
    installer = {name: installer[name] for name in _INSTALLER if name in installer}
    files["poetry.toml"] = toml_blob({"installer": installer}, notes)
    files |= copy_files(tree, lambda path, name: path == LOCK or is_package(name))
    locks = re.search(r"\bpoetry\s+lock\b([^&|;]*)", cmd)
    lock = update_lock or LOCK not in files or locks is not None
    # Each fetch has answers of its own: another run can fetch between this one and its install.
    answers = secrets.token_hex(8)
    before = f"{_BEFORE}export MPILOT_ANSWERS={answers}; "
    if lock and not locks:
        # Only here the version of a project can be known that has to be built for it.
        # Where the environment goes, or that there is none, is up to `cmd`: this makes none.
        before += "POETRY_VIRTUALENVS_CREATE=false poetry lock --no-interaction || exit; "
    spec = {
        "lock": lock,
        "regenerate": locks is not None and "--regenerate" in locks[1].split(),
        "answers": answers,
        "options": options,
        "later": builds_of(projects, notes),
        "scripts": scripted,
    }
    return FetchPlan(
        argv=(*_FETCH, *_POETRY, json.dumps(spec)),
        files=files,
        hosts=PYPI_HOSTS,
        take=(LOCK,) if lock else (),
        before=before,
        from_git=partial(_from_git, tree, settings, projects),
        notes=tuple(dict.fromkeys(notes))[:10],
    )


def _read_command(cmd: str) -> list[str] | None:
    """The options of the one `poetry install` in `cmd`, or None if it does something else (but
    making the lockfile) or has an unknown option."""
    try:
        words = shlex.split(cmd)
    except ValueError:
        return None
    found: list[str] | None = None
    while words:
        end = words.index("&&") if "&&" in words else len(words)
        step, words = words[:end], words[end + 1 :]
        while step and _WHERE.fullmatch(step[0]):
            step = step[1:]
        if step[:2] == ["poetry", "lock"] and (_IGNORED | {"--regenerate"}).issuperset(step[2:]):
            continue
        if step[:2] != ["poetry", "install"] or found is not None:
            return None
        found = []
        rest = iter(step[2:])
        for word in rest:
            name, equals, value = word.partition("=")
            if word in _IGNORED:
                continue
            if word in _SWITCHES:
                found.append(word)
            elif name in _VALUES:
                value = value if equals else next(rest, "")
                if not re.fullmatch(r"\w[\w., -]*", value):
                    return None
                found.append(f"{_VALUES[name]}={value}")
            else:
                return None
    return found


# --- the clean copy ------------------------------------------------------------------------------


def _projects(
    tree: TreeReader, notes: list[str]
) -> tuple[dict[str, dict[str, Any]], dict[str, Project], list[str]]:
    """The settings of each project Poetry looks at, by folder: the root and what they name with
    `path`. What was read of those that are not Poetry's own: it would build them to know. And
    the folders of its own ones that have a build script."""
    paths = tree.paths()
    settings: dict[str, dict[str, Any]] = {}
    projects: dict[str, Project] = {}
    scripted: list[str] = []
    todo = deque([""])
    read = 0
    while todo:
        folder = todo.popleft()
        manifest = posixpath.join(folder, "pyproject.toml")
        if folder in settings or paths.isdisjoint({manifest, posixpath.join(folder, "setup.py")}):
            continue
        read += len(tree.read_text(manifest) or "") if manifest in paths else 0
        if len(settings) >= MAX_PROJECTS or read > MAX_MANIFESTS:
            notes.append(f"{folder[:200]}: not read, there are too many projects")
            break
        raw = read_or_note(tree, manifest, notes)
        settings[folder] = _settings(raw)
        if folder and not _is_poetrys(raw):
            projects[folder] = project = read_project(tree, folder, raw)
            notes += [
                f"{folder[:200]}: could not be read without running it: {x}" for x in project.unread
            ]
        elif build := table_in(raw, "tool", "poetry").get("build"):
            _build_script(build, folder, scripted, notes)
        todo += [
            posixpath.normpath(posixpath.join(folder, each["path"], each.get("subdirectory", "")))
            for _, each in _dependencies(settings[folder])
            if isinstance(each.get("path"), str) and isinstance(each.get("subdirectory", ""), str)
        ]
        notes += [
            f"a package given as `file:` is not copied: {line[:200]}"
            for line in _requirements(settings[folder])
            if re.search(r"@\s*file:", line)
        ]
    return settings, projects, scripted


def _build_script(build: Any, folder: str, scripted: list[str], notes: list[str]) -> None:
    if not isinstance(build, dict):
        build = {"script": build}
    if not build.get("script"):
        return
    if build.get("generate-setup-file"):
        notes.append("`generate-setup-file` makes Poetry install with pip, which needs the network")
    elif len(json.dumps([*scripted, folder])) > MAX_SCRIPTS_LENGTH:
        notes.append(f"not downloaded: what the build script of {folder[:200]} needs")
    else:
        scripted.append(folder)


def _is_poetrys(raw: Mapping[str, Any]) -> bool:
    """As Poetry decides it: then it reads the project itself, and builds nothing."""
    project = table_in(raw, "project")
    if not isinstance(table_in(raw, "tool").get("poetry"), dict):
        return bool(project.get("name") and project.get("version") and not project.get("dynamic"))
    poetry = table_in(raw, "tool", "poetry")
    return poetry.get("package-mode") is False or all(
        poetry.get(key) or project.get(key) for key in ("name", "version")
    )


def _requires_python(settings: Mapping[str, Any]) -> bytes:
    """A line for PKG-INFO, if the project says it as it should."""
    wanted = table_in(settings, "project").get("requires-python")
    if not isinstance(wanted, str) or not wanted:
        return b""
    try:
        return f"Requires-Python: {SpecifierSet(wanted)}\n".encode()
    except InvalidSpecifier:
        return b""


def _settings(raw: dict[str, Any]) -> dict[str, Any]:
    build = table_in(raw, "build-system")
    project = table_in(raw, "project")
    poetry = table_in(raw, "tool", "poetry")
    result = {
        "build-system": {k: build[k] for k in ("requires", "build-backend") if k in build},
        "project": {k: project[k] for k in _PROJECT if k in project},
        "dependency-groups": table_in(raw, "dependency-groups"),
    }
    result = {name: value for name, value in result.items() if value}
    if isinstance(table_in(raw, "tool").get("poetry"), dict):  # even an empty one
        result["tool"] = {"poetry": {k: poetry[k] for k in _SETTINGS if k in poetry}}
    return result


def _dependencies(settings: Mapping[str, Any]) -> Iterator[tuple[str, dict[str, Any]]]:
    """What a project depends on in Poetry's own way: a table, or a list of them with markers."""
    poetry = table_in(settings, "tool", "poetry")
    groups = table_in(poetry, "group").values()
    for table in (
        table_in(poetry, "dependencies"),
        table_in(poetry, "dev-dependencies"),
        *(table_in(group, "dependencies") for group in groups),
    ):
        for name, value in table.items():
            for each in value if isinstance(value, list) else [value]:
                if isinstance(each, dict):
                    yield name, each


def _requirements(settings: Mapping[str, Any]) -> list[str]:
    """What it depends on in the way of the standards."""
    project = table_in(settings, "project")
    lists = [
        project.get("dependencies"),
        *table_in(project, "optional-dependencies").values(),
        *table_in(settings, "dependency-groups").values(),
    ]
    lines = [line for each in lists if isinstance(each, list) for line in each]
    return [line for line in lines if isinstance(line, str)]


def _from_git(
    tree: TreeReader, settings: Mapping[str, dict[str, Any]], projects: dict[str, Project]
) -> Iterator[str]:
    for table in settings.values():
        yield from (name for name, each in _dependencies(table) if "git" in each)
        yield from from_git(_requirements(table), {})
    yield from from_git([], projects)
    # What they depend on in turn. One table of the lockfile is one package.
    for block in (tree.read_text(LOCK) or "").split("[[package]]")[1:]:
        name = re.search(r'^name = "([\w.-]{1,200})"$', block, re.MULTILINE)
        if name and re.search(r'^type = "git"$', block, re.MULTILINE):
            yield name[1]
