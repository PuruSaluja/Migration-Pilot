"""What a Python project in the repository depends on, read without running it (SPEC §9.3).

pip asks the project's build code, which may not run while the network is open. This reads the
same answer from `pyproject.toml`, `setup.cfg` and the literal arguments in `setup.py`. For pip it
is written as a PKG-INFO, for uv into the project's settings (`fetch_uv.py`). What only running the
code can tell is in `Project.unread`: the owner is told when an install fails.

The files are the repository's (H6): what one project may cost to read is limited.
"""

from __future__ import annotations

import ast
import configparser
import posixpath
import re
import tomllib
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from typing import Any, Final

from packaging.markers import InvalidMarker, Marker
from packaging.requirements import InvalidRequirement, Requirement
from packaging.specifiers import InvalidSpecifier, SpecifierSet

from mpilot.policy.gate import TreeReader

#: A version only the build code knows. High: packages that need this one say `>=`.
UNKNOWN_VERSION: Final = "9999"
_NAME: Final = re.compile(r"(?=.{1,200}$)[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?")
_VERSION: Final = re.compile(r"[A-Za-z0-9.!+_-]{1,100}")
_EXTRA: Final = re.compile(r"[\w.-]*(?::[^\n]*)?")
_LISTS: Final = ("install_requires", "setup_requires")

#: What of `[project]` says what it depends on.
PROJECT_SETTINGS: Final = (
    *("name", "version", "description", "requires-python", "dependencies"),
    *("optional-dependencies", "dynamic"),
)

#: Limits for one project. All its requirements together, in characters; each counts for more than
#: its text, so that a million empty ones reach the limit too.
MAX_REQUIREMENTS: Final = 512 * 1024
_EACH: Final = 50
MAX_REQUIREMENT: Final = 1000  # one of them, and the key of an extra
MAX_FILES: Final = 50  # that `file:` names
MAX_FILES_READ: Final = 1 << 20  # those together, in characters
MAX_CONFIG: Final = 128 * 1024  # setup.py and setup.cfg
MAX_CONFIG_LINE: Final = 2000  # of setup.cfg: Python's parser needs the square of it
MAX_ITEMS: Final = 20_000  # of all sums of lists in setup.py together
MAX_PYPROJECT: Final = 512 * 1024
#: tomllib goes through all parts of `[a.b.c]` for each key below it, and keeps the square of the
#: number of parts of a key. Dots are counted: the parts cannot be told from versions and URLs.
MAX_HEADER_DOTS: Final = 100
MAX_SQUARED_DOTS: Final = 10_000_000  # the sum for all lines


@dataclass
class Project:
    name: str
    version: str = UNKNOWN_VERSION
    requires: list[str] = field(default_factory=list)
    extras: dict[str, list[str]] = field(default_factory=dict)
    build_requires: list[str] = field(default_factory=list)  # `setup_requires`
    unread: list[str] = field(default_factory=list)

    def pkg_info(self) -> bytes:
        lines = ["Metadata-Version: 2.1", f"Name: {self.name}", f"Version: {self.version}"]
        for extra, requires in self.by_extra().items():
            lines += [f"Provides-Extra: {extra}"] if extra else []
            condition = f'extra == "{extra}"' if extra else ""
            lines += [f"Requires-Dist: {_with_marker(each, condition)}" for each in requires]
        return ("\n".join(" ".join(line.split()) for line in lines) + "\n").encode()

    def by_extra(self) -> dict[str, list[str]]:
        """The requirements of each extra, and under "" those without one."""
        found = {"": [*self.requires]}
        for key, requires in self.extras.items():
            extra, _, marker = key.partition(":")  # `dev:python_version < "3.11"` in setup.py
            condition = f"({marker.strip()})" if marker.strip() else ""
            found.setdefault(extra.strip(), []).extend(
                _with_marker(each, condition) for each in requires
            )
        return found


class UnusableTomlError(ValueError):
    """Not TOML, or more than its reader can take."""


def read_toml(tree: TreeReader, path: str) -> dict[str, Any]:
    """What is in a TOML file of the repository; nothing if there is no such file."""
    if path not in tree.paths():
        return {}
    text = tree.read_text(path)
    if text is None or not _is_small_toml(text):
        raise UnusableTomlError(f"{path}, it is too large or not UTF-8")
    try:
        return tomllib.loads(text)
    except (ValueError, RecursionError) as exc:
        raise UnusableTomlError(f"{path}, it is not valid TOML") from exc


def read_or_note(tree: TreeReader, path: str, notes: list[str]) -> dict[str, Any]:
    try:
        return read_toml(tree, path)
    except UnusableTomlError as exc:
        notes.append(str(exc))
        return {}


def _with_marker(requirement: str, condition: str) -> str:
    parsed = Requirement(requirement)
    markers = [f"({parsed.marker})"] if parsed.marker else []
    markers += [condition] if condition else []
    parsed.marker = None
    return f"{parsed} ; {' and '.join(markers)}" if markers else str(parsed)


def read_project(tree: TreeReader, folder: str, pyproject: dict[str, Any] | None = None) -> Project:
    """The project in `folder` ("" for the root). `pyproject`: its pyproject.toml, if that has
    been read already."""
    project = Project(name=posixpath.basename(folder) or "project")
    try:
        if pyproject is None:
            pyproject = read_toml(tree, posixpath.join(folder, "pyproject.toml"))
    except UnusableTomlError as exc:
        pyproject = {}
        project.unread.append(str(exc))
    if not _NAME.fullmatch(project.name):
        project.name = "project"
    table = table_in(pyproject, "project")
    cfg = _setup_cfg(tree, folder, project)
    code = _setup_py(tree, folder)
    dynamic = _strings(table.get("dynamic"))
    from_files = table_in(pyproject, "tool", "setuptools", "dynamic")

    metadata = cfg.get("metadata", {})
    for name in (table.get("name"), metadata.get("name"), code.get("name")):
        if isinstance(name, str) and _NAME.fullmatch(name.strip()):
            project.name = name.strip()
            break
    for version in (table.get("version"), metadata.get("version"), code.get("version")):
        if isinstance(version, str) and _VERSION.fullmatch(version.strip()):
            project.version = version.strip()
            break

    lines_of = _Requirements(tree, folder, project).read
    options = cfg.get("options", {})
    if table and "dependencies" not in dynamic:
        project.requires = lines_of(table.get("dependencies"), "project.dependencies")
    elif "dependencies" in from_files:
        project.requires = lines_of(from_files["dependencies"], "project.dependencies")
    elif "install_requires" in options:
        project.requires = lines_of(_cfg_list(options["install_requires"]), "install_requires")
    elif "install_requires" in code:
        project.requires = lines_of(code["install_requires"], "install_requires")
    elif "dependencies" in dynamic:
        project.unread.append("the dependencies of pyproject.toml are `dynamic`")
    elif not (cfg or code) or any(
        table_in(pyproject, "tool", *keys) for keys in (("poetry",), ("flit", "metadata"))
    ):
        project.unread.append("no dependencies in `[project]` of pyproject.toml")

    if table and "optional-dependencies" not in dynamic:
        extras: Any = table.get("optional-dependencies")
    else:
        in_cfg = {k: _cfg_list(v) for k, v in cfg.get("options.extras_require", {}).items()}
        extras = from_files.get("optional-dependencies") or in_cfg or code.get("extras_require")
        if not extras and "optional-dependencies" in dynamic:
            project.unread.append("the optional dependencies of pyproject.toml are `dynamic`")
    for key, value in extras.items() if isinstance(extras, dict) else ():
        if _is_extra(key):
            project.extras[key] = lines_of(value, f"the extra {key}")
        else:
            project.unread.append(f"the extra {str(key)[:80]!r}")
    project.build_requires = lines_of(
        _cfg_list(options.get("setup_requires", "")) or code.get("setup_requires"),
        "setup_requires",
    )
    if not table or dynamic:  # else setuptools does not use them
        project.unread += [f"`{name}` in setup.py" for name in code.get("unread", [])]
    return project


class _Requirements:
    """The requirements of one project, within its limits."""

    def __init__(self, tree: TreeReader, folder: str, project: Project) -> None:
        self._tree, self._folder, self._project = tree, folder, project
        self._left = MAX_REQUIREMENTS
        self._files_left = MAX_FILES_READ
        self._files: dict[str, list[str]] = {}

    def read(self, value: Any, where: str) -> list[str]:
        """A list, a `file: a.txt, b.txt` or `{file = ["a.txt"]}`, or the lines of a string."""
        if isinstance(value, dict):
            names = value.get("file")
            names = [names] if isinstance(names, str) else _strings(names)
        elif isinstance(value, str) and value.strip().startswith("file:"):
            names = [name.strip() for name in value.strip()[5:].split(",")]
        else:
            return self._valid(_strings(value), where)
        return [each for name in names for each in self._valid(self._file(name), where)]

    def _file(self, name: str) -> list[str]:
        path = posixpath.normpath(posixpath.join(self._folder, name))
        if path not in self._files:
            text = self._tree.read_text(path) if len(self._files) < MAX_FILES else None
            if text is None or len(text) > self._files_left:
                self._project.unread.append(f"{path[:80]!r}")
                text = ""
            self._files_left -= len(text)
            self._files[path] = _requirement_lines(text)
        return self._files[path]

    def _valid(self, requirements: Iterable[str], where: str) -> list[str]:
        kept = []
        for each in requirements:
            if self._left <= 0:
                self._project.unread.append(f"{where}: too many")
                break
            self._left -= len(each) + _EACH
            if _is_requirement(each):
                kept.append(each)
            else:
                self._project.unread.append(f"{each[:80]!r} in {where}")
        return kept


def _is_requirement(text: str) -> bool:
    try:
        text.encode()
        return len(text) <= MAX_REQUIREMENT and bool(_with_marker(text, ""))
    except (InvalidRequirement, RecursionError, UnicodeEncodeError):
        return False


def _is_extra(key: Any) -> bool:
    if not isinstance(key, str) or len(key) > MAX_REQUIREMENT or not _EXTRA.fullmatch(key):
        return False
    marker = key.partition(":")[2].strip()
    try:
        return not marker or bool(str(Marker(marker)))
    except (InvalidMarker, RecursionError, UnicodeEncodeError):  # the last: "\ud800"
        return False


def _is_small_toml(text: str) -> bool:
    if len(text) > MAX_PYPROJECT:
        return False
    dots = [(line.lstrip()[:1], line.count(".")) for line in text.split("\n")]
    return sum(n * n for _, n in dots) <= MAX_SQUARED_DOTS and all(
        n <= MAX_HEADER_DOTS for first, n in dots if first == "["
    )


def table_in(value: Any, *keys: str) -> dict[str, Any]:
    """The table under `keys`; an empty one if there is none."""
    for key in keys:
        value = value.get(key) if isinstance(value, dict) else None
    return value if isinstance(value, dict) else {}


def requires_python_line(settings: Mapping[str, Any]) -> bytes:
    """A line for PKG-INFO, if the project says it as it should."""
    wanted = table_in(settings, "project").get("requires-python")
    if not isinstance(wanted, str) or not wanted:
        return b""
    try:
        return f"Requires-Python: {SpecifierSet(wanted)}\n".encode()
    except InvalidSpecifier:
        return b""


def poetry_dependencies(settings: Mapping[str, Any]) -> Iterator[tuple[str, dict[str, Any]]]:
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


def standard_requirements(settings: Mapping[str, Any]) -> list[str]:
    """What it depends on in the way of the standards."""
    project = table_in(settings, "project")
    lists = [
        project.get("dependencies"),
        *table_in(project, "optional-dependencies").values(),
        *table_in(settings, "dependency-groups").values(),
    ]
    lines = [line for each in lists if isinstance(each, list) for line in each]
    return [line for line in lines if isinstance(line, str)]


def _strings(value: Any) -> list[str]:
    if isinstance(value, str):
        return _requirement_lines(value)
    return [each for each in value if isinstance(each, str)] if isinstance(value, list) else []


def _requirement_lines(text: str) -> list[str]:
    lines = (re.sub(r"(?:^|\s)#.*", "", line).strip() for line in text.splitlines())
    return [line for line in lines if line and not line.startswith("-")]


def _setup_cfg(tree: TreeReader, folder: str, project: Project) -> dict[str, dict[str, str]]:
    """The sections of setup.cfg that count, read as setuptools does."""
    text = tree.read_text(posixpath.join(folder, "setup.cfg"))
    if text is None:
        return {}
    parser = configparser.RawConfigParser(strict=False)
    parser.optionxform = str  # type: ignore[assignment,method-assign]
    try:
        if len(text) > MAX_CONFIG or max(map(len, text.split("\n"))) > MAX_CONFIG_LINE:
            raise configparser.Error("too large")
        parser.read_string(text)
        names = ("metadata", "options", "options.extras_require")
        return {name: dict(parser[name]) for name in names if parser.has_section(name)}
    except (configparser.Error, ValueError, AttributeError):
        project.unread.append("setup.cfg")
        return {}


def _cfg_list(value: str) -> str:
    """setuptools: one per line or, on a single line, separated by `;`."""
    value = value.strip()
    return value if "\n" in value or value.startswith("file:") else value.replace(";", "\n")


def _setup_py(tree: TreeReader, folder: str) -> dict[str, Any]:
    """The literal arguments of `setup()`, and in "unread" those that have to be computed."""
    path = posixpath.join(folder, "setup.py")
    if path not in tree.paths():
        return {}
    text = tree.read_text(path)
    if text is None or len(text) > MAX_CONFIG:
        return {"unread": ["everything"]}
    try:
        return _arguments(ast.parse(text))
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return {"unread": ["everything"]}


def _arguments(module: ast.Module) -> dict[str, Any]:
    changed = _changed(module)
    literal = _Literals()
    known = literal.known
    for node in module.body:
        if isinstance(node, ast.Assign | ast.AnnAssign) and node.value is not None:
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                if isinstance(target, ast.Name):
                    known[target.id] = literal.value(node.value)
                    if _uses(node.value, changed):
                        changed.add(target.id)
    found: dict[str, Any] = {}
    unread = []
    calls = [n for n in ast.walk(module) if isinstance(n, ast.Call) and _called(n) == "setup"]
    for argument in (each for call in calls for each in call.keywords):
        if argument.arg is None:
            unread.append("**")
        elif argument.arg in (*_LISTS, "extras_require", "name", "version"):
            value = literal.value(argument.value)
            if value is not None:
                found[argument.arg] = value
            if argument.arg not in ("name", "version") and (
                value is None or _uses(argument.value, changed)
            ):
                unread.append(argument.arg)
    return {**found, "unread": unread if calls else ["everything"]}


def _changed(module: ast.Module) -> set[str]:
    """The names whose value can be another one than that of their one assignment: assigned again,
    or given to something that can change it (`X.append(...)`, `X["dev"] = ...`, `f(X)`, `Y = X`).
    The value is used all the same, and the owner is told when the install fails."""
    assigned: set[str] = set()
    changed: set[str] = set()
    for node in ast.walk(module):
        given: list[ast.expr] = []
        if isinstance(node, ast.Name) and not isinstance(node.ctx, ast.Load):
            (changed if node.id in assigned else assigned).add(node.id)
        elif isinstance(node, ast.Attribute | ast.Assign) or (
            isinstance(node, ast.Subscript) and not isinstance(node.ctx, ast.Load)
        ):
            given = [node.value]
        elif isinstance(node, ast.Call) and _called(node) != "setup":
            given = [*node.args, *(each.value for each in node.keywords)]
        changed.update(each.id for each in given if isinstance(each, ast.Name))
    return changed


def _uses(value: ast.expr, names: set[str]) -> bool:
    return any(isinstance(node, ast.Name) and node.id in names for node in ast.walk(value))


def _called(call: ast.Call) -> str:
    if isinstance(call.func, ast.Attribute):
        return call.func.attr
    return call.func.id if isinstance(call.func, ast.Name) else ""


class _Literals:
    def __init__(self) -> None:
        self.known: dict[str, Any] = {}  # the value of each name so far
        self._left = MAX_ITEMS

    def value(self, node: ast.expr) -> Any:
        """The value of a literal, a name of one, or a sum of lists; None for anything else."""
        if isinstance(node, ast.Name):
            return self.known.get(node.id)
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            left, right = self.value(node.left), self.value(node.right)
            if not isinstance(left, list) or not isinstance(right, list):
                return None
            self._left -= len(left) + len(right)
            return left + right if self._left >= 0 else None
        if isinstance(node, ast.List | ast.Tuple):
            items = [self.value(item) for item in node.elts]
            return None if None in items else items
        if isinstance(node, ast.Dict):
            table = {}
            for key, each in zip(node.keys, node.values, strict=True):
                name = self.value(key) if key is not None else None
                item = self.value(each)
                if not isinstance(name, str) or item is None:
                    return None
                table[name] = item
            return table
        return (
            node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None
        )
