"""The fetch of uv (SPEC §9.3), checked with the version the images have: uv 0.13.9.

`uv_fetch.py` does it, in the container. Its clean copy has the lockfile and, for each project of
the repository that uv looks at, a pyproject.toml of ours: what it depends on, what its build
needs, and those settings of uv that say which packages to get and from where. The rest of the
settings and all code stay out.

The install runs offline from the cache, which is read-only there, and uv wants to write to it:
it gets a copy in which the unpacked packages, the large part, are links to the files.
"""

from __future__ import annotations

import datetime
import fnmatch
import json
import posixpath
import re
import shlex
from collections import deque
from collections.abc import Iterator, Mapping
from functools import partial
from pathlib import Path
from typing import Any, Final

from mpilot.detect.env import EnvDetection
from mpilot.models.artifacts import FileBlob
from mpilot.policy.gate import TreeReader
from mpilot.sandbox.cache import CACHE_ENV
from mpilot.verify.fetch import PYPI_HOSTS, FetchPlan, copy_files, is_package
from mpilot.verify.fetch_python import MAX_PROJECTS, builds_of, from_git
from mpilot.verify.python_metadata import (
    UNKNOWN_VERSION,
    Project,
    UnusableTomlError,
    read_project,
    read_toml,
)

LOCK: Final = "uv.lock"
MAX_GLOBS: Final = 50

#: The second script imports from the first, and both are only text here.
_SCRIPTS: Final = [
    (f"mpilot.verify.{name}", Path(__file__).with_name(f"{name}.py").read_text(encoding="utf-8"))
    for name in ("pip_fetch", "uv_fetch")
]
_LOADER: Final = """
import json, sys, types
for name, text in json.loads(sys.argv[1]):
    module = sys.modules[name] = types.ModuleType(name)
    exec(compile(text, name, "exec"), module.__dict__)
sys.exit(module.main(json.loads(sys.argv[2])))
"""
_UV: Final = ("/usr/local/bin/python", "-I", "-c", _LOADER, json.dumps(_SCRIPTS))
#: The image's Python, whatever `.python-version` says: there is no other, and none is downloaded.
_PYTHON: Final = {
    "UV_PYTHON": "/usr/local/bin/python",
    "UV_PYTHON_PREFERENCE": "only-system",
    "UV_PYTHON_DOWNLOADS": "never",
}
_FETCH: Final = ("/usr/bin/env", "UV_NO_PROGRESS=1", "UV_LINK_MODE=symlink")

_CACHE: Final = CACHE_ENV["UV_CACHE_DIR"]
_BEFORE: Final = (
    "{ mpilot_uv=$(mktemp -d) && trap 'rm -rf \"$mpilot_uv\"' EXIT && "
    f'mpilot_ok=1 && for mpilot_from in {_CACHE}/*-v*; do case "$mpilot_from" in '
    '*/builds-v*) ;; */archive-v*) cp -rs "$mpilot_from" "$mpilot_uv/" ;; '
    '*) cp -r "$mpilot_from" "$mpilot_uv/" ;; esac || mpilot_ok=; done && [ "$mpilot_ok" ] && '
    f'export UV_CACHE_DIR="$mpilot_uv" UV_LINK_MODE=copy UV_OFFLINE=true UV_NO_PROGRESS=1 '
    f"{' '.join(f'{name}={value}' for name, value in _PYTHON.items())}; }} || "
    '{ echo "[mpilot] the package cache cannot be copied" >&2; exit 1; }; '
)

#: Options of `uv sync` that say what is installed; and those that make no difference to that.
_SWITCHES: Final = frozenset(
    {
        *("--all-extras", "--all-groups", "--all-packages", "--dev", "--no-default-groups"),
        *("--no-dev", "--no-editable", "--no-install-local", "--no-install-project"),
        *("--no-install-workspace", "--no-sources", "--only-dev"),
    }
)
_VALUES: Final = frozenset(
    {
        *("--extra", "--group", "--no-extra", "--no-group", "--no-install-package"),
        *("--only-group", "--package"),
    }
)
_IGNORED: Final = frozenset(
    {
        *("--compile-bytecode", "--exact", "--frozen", "--inexact", "--locked", "--no-progress"),
        *("--quiet", "--verbose", "-q", "-v"),
    }
)

#: `[tool.uv]` and uv.toml: which packages, in which versions, from where. The rest can move the
#: cache, name a Python or start a program (`keyring-provider`).
_SETTINGS: Final = frozenset(
    {
        *("build-constraint-dependencies", "conflicts", "constraint-dependencies"),
        *("default-groups", "dependency-groups", "dependency-metadata", "dev-dependencies"),
        *("environments", "exclude-dependencies", "exclude-newer", "exclude-newer-package"),
        *("extra-build-dependencies", "extra-index-url", "find-links", "fork-strategy", "index"),
        *("index-strategy", "index-url", "managed", "minimum-libc-version", "no-binary"),
        *("no-binary-package", "no-build"),
        *("no-build-package", "no-index", "no-sources", "no-sources-package"),
        *(
            "override-dependencies",
            "package",
            "prerelease",
            "prerelease-package",
            "required-environments",
        ),
        *("required-version", "resolution", "sources", "upgrade-package", "workspace"),
    }
)
_PROJECT: Final = ("name", "version", "requires-python", "dependencies", "optional-dependencies")


def plan_uv_fetch(
    detection: EnvDetection, tree: TreeReader, cmd: str, update_lock: bool
) -> FetchPlan | None:
    """The fetch for the install command `cmd`; None if that is not uv's."""
    python = detection.python
    if detection.profile.package_manager != "uv" or python is None:
        return None
    asked = _read_command(cmd)
    options = asked if asked is not None else _read_command(python.install_cmd.value) or []
    notes: list[str] = []
    if asked is None:
        notes.append("install_cmd is not a plain `uv sync`: fetched for the detected one")

    settings, projects, unversioned = _projects(tree, notes)
    files = {
        posixpath.join(folder, "pyproject.toml"): _blob(table, notes)
        for folder, table in settings.items()
    }
    config, key = "pyproject.toml", "tool.uv.dependency-metadata"
    if "uv.toml" in tree.paths():  # then uv ignores `[tool.uv]`
        config, key = "uv.toml", "dependency-metadata"
        files[config] = _blob(_only_settings(_read(tree, config, notes)), notes)
    files |= copy_files(tree, lambda path, name: path == LOCK or is_package(name))
    lock = update_lock or LOCK not in files
    spec = {
        "lock": lock,
        "options": options,
        "later": builds_of(projects, notes),
        "config": config,
        "key": key,
        "unversioned": sorted(unversioned),
    }
    return FetchPlan(
        argv=(*_FETCH, *(f"{k}={v}" for k, v in _PYTHON.items()), *_UV, json.dumps(spec)),
        files=files,
        hosts=PYPI_HOSTS,
        take=(LOCK,) if lock else (),
        before=_BEFORE,
        from_git=partial(_from_git, settings, projects),
        notes=tuple(dict.fromkeys(notes))[:10],
    )


def _normal(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _read_command(cmd: str) -> list[str] | None:
    """The options of the one `uv sync` in `cmd`, or None if it does something else (but making
    the lockfile or the virtual environment) or has an unknown option."""
    try:
        words = shlex.split(cmd)
    except ValueError:
        return None
    found: list[str] | None = None
    while words:
        end = words.index("&&") if "&&" in words else len(words)
        step, words = words[:end], words[end + 1 :]
        if step in (["uv", "lock"], ["uv", "venv"]):
            continue
        if step[:2] != ["uv", "sync"] or found is not None:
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
                if not re.fullmatch(r"\w[\w.-]*", value):
                    return None
                found.append(f"{name}={value}")
            else:
                return None
    return found


# --- the clean copy ------------------------------------------------------------------------------


def _projects(
    tree: TreeReader, notes: list[str]
) -> tuple[dict[str, dict[str, Any]], dict[str, Project], set[str]]:
    """The projects uv looks at, by folder: the root, the members of its workspace, and what they
    name with `path`. For each the settings to put there, and what was read of it. Then the names
    of those whose version is made up."""
    paths = tree.paths()
    settings: dict[str, dict[str, Any]] = {}
    projects: dict[str, Project] = {}
    unversioned: set[str] = set()
    todo = deque([""])
    while todo:
        folder = todo.popleft()
        manifest = posixpath.join(folder, "pyproject.toml")
        if folder in settings or paths.isdisjoint({manifest, posixpath.join(folder, "setup.py")}):
            continue
        if len(settings) >= MAX_PROJECTS:
            notes.append(f"{folder[:200]}: not read, there are too many projects")
            break
        raw = _read(tree, manifest, notes)
        settings[folder], project = _settings(tree, folder, raw)
        if project is not None:
            projects[folder] = project
            table = _table(raw, "project")
            if settings[folder]["project"]["version"] == UNKNOWN_VERSION and (
                "version" not in table or "version" in _dynamic(table)
            ):
                unversioned.add(_normal(project.name))
            where = folder or "the project"
            notes += [f"{where}: could not be read without running it: {x}" for x in project.unread]
        uv = _table(raw, "tool", "uv")
        if not folder:
            todo += _members(paths, _table(uv, "workspace"), notes)
        todo += [
            posixpath.normpath(posixpath.join(folder, source["path"]))
            for _, source in _sources(uv)
            if isinstance(source.get("path"), str)
        ]
    return settings, projects, unversioned


def _dynamic(table: Mapping[str, Any]) -> list[Any]:
    names = table.get("dynamic")
    return names if isinstance(names, list) else []


def _members(paths: frozenset[str], workspace: Mapping[str, Any], notes: list[str]) -> list[str]:
    """The folders the workspace can mean. A pattern with `**` matches more here than it does for
    uv (`*` then also more than one folder): uv looks again."""
    members = workspace.get("members")
    names = [x for x in (members if isinstance(members, list) else []) if isinstance(x, str)]
    wanted = {posixpath.normpath(name) for name in names if len(name) < 200}
    patterns = sorted(x for x in wanted if re.search(r"[*?\[]", x))
    if len(patterns) > MAX_GLOBS:
        notes.append(f"the workspace has more than {MAX_GLOBS} patterns: the others are not read")
    globs = [
        # `**` is any number of folders, none too. Without it there are as many as in the pattern.
        (
            re.compile(fnmatch.translate(re.sub(r"\*\*/|/\*\*$", "*", x))),
            None if "**" in x else x.count("/"),
        )
        for x in patterns[:MAX_GLOBS]
    ]
    folders = (path.rpartition("/")[0] for path in paths if path.endswith("/pyproject.toml"))
    return sorted(
        x
        for x in folders
        if x in wanted or any(depth in (None, x.count("/")) and g.match(x) for g, depth in globs)
    )


def _settings(
    tree: TreeReader, folder: str, raw: dict[str, Any]
) -> tuple[dict[str, Any], Project | None]:
    build = _table(raw, "build-system")
    result: dict[str, Any] = {
        "build-system": {k: build[k] for k in ("requires", "build-backend") if k in build}
    }
    table = _table(raw, "project")
    project = None
    if table or folder:  # else the root is only that of a workspace
        project = read_project(tree, folder, raw)
        dynamic = _dynamic(table) if table else ["dependencies", "optional-dependencies"]
        found = {k: table[k] for k in _PROJECT if k in table}
        found = {"name": project.name, "version": project.version, **found}
        if "version" in dynamic:  # then it is not in the lockfile either
            found["version"] = UNKNOWN_VERSION
        by_extra = project.by_extra()
        if "dependencies" in dynamic:
            found["dependencies"] = by_extra.pop("")
        if "optional-dependencies" in dynamic:
            found["optional-dependencies"] = {k: v for k, v in by_extra.items() if k}
        result["project"] = found
    result["dependency-groups"] = _table(raw, "dependency-groups")
    result["tool"] = {"uv": _only_settings(_table(raw, "tool", "uv"))}
    # A `[build-system]` makes a package of a project, even an empty one.
    return {name: value for name, value in result.items() if value}, project


def _only_settings(table: Mapping[str, Any]) -> dict[str, Any]:
    return {name: value for name, value in table.items() if name in _SETTINGS}


def _read(tree: TreeReader, path: str, notes: list[str]) -> dict[str, Any]:
    try:
        return read_toml(tree, path)
    except UnusableTomlError as exc:
        notes.append(str(exc))
        return {}


def _table(value: Any, *keys: str) -> dict[str, Any]:
    for key in keys:
        value = value.get(key) if isinstance(value, dict) else None
    return value if isinstance(value, dict) else {}


def _sources(uv: Mapping[str, Any]) -> Iterator[tuple[str, dict[str, Any]]]:
    """`[tool.uv.sources]`: a package has one source, or a list of them with markers."""
    for name, value in _table(uv, "sources").items():
        for source in value if isinstance(value, list) else [value]:
            if isinstance(source, dict):
                yield name, source


_REQUIREMENTS: Final = (
    *("build-constraint-dependencies", "constraint-dependencies", "dev-dependencies"),
    "override-dependencies",
)


def _from_git(
    settings: Mapping[str, dict[str, Any]], projects: dict[str, Project]
) -> Iterator[str]:
    for table in settings.values():
        yield from (
            name for name, source in _sources(_table(table, "tool", "uv")) if "git" in source
        )
        uv = _table(table, "tool", "uv")
        lists = [*_table(table, "dependency-groups").values(), *(uv.get(x) for x in _REQUIREMENTS)]
        lines = [x for each in lists if isinstance(each, list) for x in each]
        yield from from_git([x for x in lines if isinstance(x, str)], {})
    yield from from_git([], projects)


# --- writing TOML --------------------------------------------------------------------------------


def _blob(table: Mapping[str, Any], notes: list[str]) -> FileBlob:
    try:
        text = "\n".join([*_toml(table, ""), ""])
    except RecursionError:
        notes.append("the settings of uv are nested too deeply")
        text = ""
    except ValueError:  # a number too long to write
        notes.append("the settings of uv have a number that is too large")
        text = ""
    return FileBlob(mode="100644", data=text.encode())


def _toml(table: Mapping[str, Any], at: str) -> Iterator[str]:
    """A table and those in it. uv is told more by adding `[[...]]` at the end of the file, so the
    lists of tables are written like that too."""
    later = []
    for key, value in table.items():
        if isinstance(value, dict) or (value and _is_tables(value) and key in _ADDED_TO):
            later.append((f"{at}{_key(key)}", value))
        elif value != [] or key not in _ADDED_TO:
            yield f"{_key(key)} = {_value(value)}"
    for name, value in later:
        for each in value if isinstance(value, list) else [value]:
            yield f"[[{name}]]" if isinstance(value, list) else f"[{name}]"
            yield from _toml(each, f"{name}.")


_ADDED_TO: Final = ("dependency-metadata",)


def _is_tables(value: Any) -> bool:
    return isinstance(value, list) and all(isinstance(each, dict) for each in value)


def _key(text: str) -> str:
    return text if re.fullmatch(r"[A-Za-z0-9_-]+", text) else _string(text)


def _string(text: str) -> str:
    """A string of JSON is one of TOML, if it has the characters themselves (but DEL)."""
    return json.dumps(text, ensure_ascii=False).replace("\x7f", "\\u007F")


def _value(value: Any) -> str:
    if isinstance(value, dict):
        return "{" + ", ".join(f"{_key(k)} = {_value(v)}" for k, v in value.items()) + "}"
    if isinstance(value, list):
        return "[" + ", ".join(map(_value, value)) + "]"
    if isinstance(value, str):
        return _string(value)
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, datetime.date | datetime.time):
        return value.isoformat()
    return repr(value)  # a number
