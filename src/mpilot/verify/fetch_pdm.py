"""The fetch of PDM (SPEC §9.3), checked with the version the images have: PDM 2.26.9.

`pdm_fetch.py` does it, in the container. Its clean copy has the lockfile and, for the root and
each folder it depends on by path, a pyproject.toml of ours with what the project depends on and
where packages come from. All code, the scripts and plugins of the project, and the settings that
do not say which packages to get, stay out.

The install runs offline and gets the answers the index gave in the fetch. Its command `pdm` is
`pdm_offline.py`, which starts the PDM of the image with a cache that is thrown away afterwards.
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

from mpilot.detect.env import EnvDetection
from mpilot.models.artifacts import FileBlob
from mpilot.policy.gate import TreeReader
from mpilot.sandbox.cache import CACHE_ENV
from mpilot.verify.fetch import (
    LOADER,
    PYPI_HOSTS,
    FetchPlan,
    copy_files,
    is_package,
    program,
    scripts,
)
from mpilot.verify.fetch_poetry import MAX_MANIFESTS, POETRY_SETTINGS
from mpilot.verify.fetch_python import MAX_PROJECTS, builds_of, folder_of, from_git
from mpilot.verify.python_metadata import (
    PROJECT_SETTINGS,
    Project,
    poetry_dependencies,
    read_or_note,
    read_project,
    requires_python_line,
    standard_requirements,
    table_in,
)
from mpilot.verify.toml_text import toml_blob

LOCK: Final = "pdm.lock"
MAX_OPTIONS_LENGTH: Final = 5000  # part of the same argument as `MAX_BUILDS_LENGTH`
PYLOCK: Final = "pylock.toml"  # if `lock.format` says so
_PYTHON: Final = "/opt/tools/pdm/bin/python"
_SCRIPTS: Final = scripts("pip_fetch", "index_answers", "pdm_offline", "pdm_fetch")
_PDM: Final = (_PYTHON, "-I", "-c", LOADER, json.dumps(_SCRIPTS))
_CACHE: Final = CACHE_ENV["PDM_CACHE_DIR"]
_FETCH: Final = ("/usr/bin/env", "PDM_CHECK_UPDATE=false", f"MPILOT_CACHE={_CACHE}")

_OFFLINE: Final = program("index_answers", "pdm_offline")
#: uv has a cache of its own, and nothing is in it.
_BEFORE: Final = (
    "{ mpilot_pdm=$(mktemp -d) && trap 'rm -rf \"$mpilot_pdm\"' EXIT && "
    f'printf %s {shlex.quote(_OFFLINE)} > "$mpilot_pdm/pdm" && '
    'export PDM_CACHE_DIR="$mpilot_pdm/cache" PDM_CHECK_UPDATE=false PDM_USE_UV=false '
    f"MPILOT_CACHE={_CACHE}; }} || "
    '{ echo "[mpilot] the package cache cannot be prepared" >&2; exit 1; }; '
    f'pdm() {{ {_PYTHON} -I "$mpilot_pdm/pdm" "$@"; }}; '
)

#: Options of PDM. Those that say which packages: without a value and with one.
_GROUPS: Final = frozenset(
    {"-d", "--dev", "--prod", "--production", "--no-default", "--without-default"}
)
_GROUP_VALUES: Final = frozenset({"-G", "--group", "--with", "--without"})
#: And those that make no difference to that, or that this fetch always has.
_IGNORED: Final = frozenset({"-q", "--quiet", "-v", "--verbose", "-vv", "-vvv"})
_IGNORED_INSTALL: Final = frozenset(
    {
        *("--no-isolation", "--fail-fast", "-x", "--check"),
        *("--clean", "--only-keep", "--reinstall", "--clean-unselected"),
    }
)
_INSTALL: Final = frozenset(
    {"--frozen-lockfile", "--no-lock", "--plugins", "--no-self", "--no-editable"}
)
_LOCK: Final = frozenset(
    {
        *("--update-reuse", "--append"),
        *("--no-cross-platform", "--static-urls", "--no-static-urls"),
    }
)
_LOCK_VALUES: Final = frozenset(
    {"-S", "--strategy", "--python", "--platform", "--implementation", "--exclude-newer"}
)
_SKIP: Final = frozenset({"-k", "--skip"})  # scripts of the project: none runs in the fetch

#: `source` as a whole, with a password if there is one: PDM compares its hash with the lockfile's.
_PDM_SETTINGS: Final = (
    *("dev-dependencies", "resolution", "source", "distribution", "package-type", "plugins"),
    "ignore_package_warnings",
)
#: pdm.toml. The rest can move the cache or the environment, or has credentials.
_CONFIG: Final = {
    "strategy": ("update", "resolve_max_rounds", "inherit_metadata"),
    "lock": ("format",),
    "pypi": ("url", "verify_ssl", "ignore_stored_index", "json_api"),
}
_SOURCE: Final = ("url", "verify_ssl", "type", "include_packages", "exclude_packages")
#: How a path begins that goes from the folder of the project.
_ROOT: Final = re.compile(
    r"(?:file:/*)?(?:\$\{PROJECT_ROOT\}|\{root(?::uri)?\}|%7Broot:uri%7D)/*|file:/*(?=\.)"
)


def plan_pdm_fetch(
    detection: EnvDetection, tree: TreeReader, cmd: str, update_lock: bool
) -> FetchPlan | None:
    """The fetch for the install command `cmd`; None if that is not PDM's."""
    python = detection.python
    if detection.profile.package_manager != "pdm" or python is None:
        return None
    notes: list[str] = []
    asked = _read_command(cmd)
    # `cmd` makes the lockfile. Of one we cannot read we do not know: `pdm lock --check` makes none.
    own = any(step[0] == "lock" for step in asked or [])
    if asked is None:
        notes.append("install_cmd is not a plain `pdm install`: fetched for the detected one")
        asked = _read_command(python.install_cmd.value) or [["install"]]

    settings, projects = _projects(tree, notes)
    files: dict[str, FileBlob] = {}
    for folder, table in settings.items():
        files[posixpath.join(folder, "pyproject.toml")] = toml_blob(table, notes)
        info = projects[folder].pkg_info() + requires_python_line(table)
        files[posixpath.join(folder, "PKG-INFO")] = FileBlob(mode="100644", data=info)
    config: dict[str, Any] = {}
    for name in ("pdm.toml", ".pdm.toml"):  # the old one counts, if there are both
        raw = read_or_note(tree, name, notes)
        if name in tree.paths():
            files[name] = toml_blob(_config(raw), notes)
        config |= raw
    if config.get("use_uv"):
        notes.append("`use_uv` is not used: PDM itself installs")
    files |= copy_files(tree, lambda path, name: path in (LOCK, PYLOCK) or is_package(name))

    wants_pylock = table_in(config, "lock").get("format") == "pylock"
    lock = PYLOCK if wants_pylock and (PYLOCK in files or LOCK not in files) else LOCK
    options = table_in(read_or_note(tree, "pyproject.toml", notes), "tool", "pdm", "options")
    steps = [_as_install(_with_options(step, options, notes)) for step in asked]
    locks = [step for step in steps if step[0] == "lock"]
    installs = [step for step in steps if step[0] != "lock"]
    # Each fetch has answers of its own: another run can fetch between this one and its install.
    answers = secrets.token_hex(8)
    before = f"{_BEFORE}export MPILOT_ANSWERS={answers}; "
    if not (own or update_lock or lock not in files):
        locks = []
    elif not locks:
        locks = [
            ["lock", "--update-reuse"] if lock in files else ["lock", *_groups_of(installs)],
        ]
    if locks and not own:
        # Only the install can know the version of a project that has to be built for it, so the
        # lockfile is made there again. Where the environment goes is up to `cmd`: this makes none.
        for step in locks:
            before += f"MPILOT_PYTHON=/usr/local/bin/python pdm {shlex.join(step)} || exit; "
    spec = {"answers": answers, "steps": [*locks, *installs], "later": builds_of(projects, notes)}
    return FetchPlan(
        argv=(*_FETCH, *_PDM, json.dumps(spec)),
        files=files,
        hosts=PYPI_HOSTS,
        take=(lock,) if locks else (),
        before=before,
        from_git=partial(_from_git, tree, settings, projects),
        notes=tuple(dict.fromkeys(notes))[:10],
    )


# --- the install command -------------------------------------------------------------------------


def _read_command(cmd: str) -> list[list[str]] | None:
    """The arguments of every `pdm` in `cmd`, or None if it does something else than locking and
    installing, or has an unknown option."""
    try:
        words = shlex.split(cmd)
    except ValueError:
        return None
    steps: list[list[str]] = []
    while words:
        end = words.index("&&") if "&&" in words else len(words)
        step, words = words[:end], words[end + 1 :]
        if len(step) < 2 or step[0] != "pdm" or step[1] not in ("lock", "install", "sync"):
            return None
        options = _read_options(step[1], step[2:])
        if options is None:
            return None
        steps.append([step[1], *options])
    return steps if any(step[0] != "lock" for step in steps) else None


def _as_install(step: list[str]) -> list[str]:
    """`pdm sync` is an install that never makes a lockfile."""
    return ["install", *step[1:], "--frozen-lockfile"] if step[0] == "sync" else step


def _read_options(command: str, words: list[str]) -> list[str] | None:
    lock = command == "lock"
    alone = _GROUPS | (_LOCK if lock else _INSTALL)
    ignored = _IGNORED if lock else _IGNORED | _IGNORED_INSTALL
    valued = _GROUP_VALUES | (_LOCK_VALUES if lock else frozenset())
    found: list[str] = []
    rest = iter(words)
    for word in rest:
        name, equals, value = word.partition("=")
        if word in ignored:
            continue
        if word in alone:
            found.append(word)
        elif name in valued or name in _SKIP:
            value = value if equals else next(rest, "")
            if not re.fullmatch(r"[\w:.,<>=!~*][\w:.,<>=!~* -]*", value):
                return None
            found += [name, value] if name in valued else []
        else:
            return None
    return found


def _with_options(step: list[str], options: Mapping[str, Any], notes: list[str]) -> list[str]:
    """PDM puts `[tool.pdm.options]` of the project between a command and its own options."""
    more = options.get(step[0])
    if not isinstance(more, list) or not all(isinstance(each, str) for each in more):
        return step
    small = sum(len(each) for each in more) <= MAX_OPTIONS_LENGTH and len(more) <= 100
    read = _read_options(step[0], more) if small else None
    if read is None:
        notes.append(f"`[tool.pdm.options]` has unknown options for `{step[0]}`: not used")
    return [step[0], *(read or []), *step[1:]]


def _groups_of(installs: list[list[str]]) -> list[str]:
    """The groups `pdm install` puts into a lockfile it has to make."""
    plain = [step for step in installs if "--plugins" not in step]
    rest = iter(plain[0][1:] if plain else [])
    found: list[str] = []
    for word in rest:
        if word in _GROUP_VALUES:
            found += [word, next(rest)]
        elif word in _GROUPS:
            found.append(word)
    return found


# --- the clean copy ------------------------------------------------------------------------------


def _projects(
    tree: TreeReader, notes: list[str]
) -> tuple[dict[str, dict[str, Any]], dict[str, Project]]:
    """The settings of each project PDM looks at, by folder: the root and what they depend on by
    path; and what was read of them, for those PDM would build to know."""
    paths = tree.paths()
    settings: dict[str, dict[str, Any]] = {}
    projects: dict[str, Project] = {}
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
        settings[folder] = table = _settings(raw)
        projects[folder] = project = read_project(tree, folder, raw)
        if table_in(raw, "project").get("dynamic") or not (
            "project" in raw or table_in(raw, "tool", "poetry")
        ):
            where = folder[:200] or "the project"
            notes += [f"{where}: could not be read without running it: {x}" for x in project.unread]
        named = [folder_of(_ROOT.sub("file:./", line)) for line in _requirements(table)]
        named += [
            each["path"]
            for _, each in poetry_dependencies(table)
            if isinstance(each.get("path"), str)
        ]
        todo += [posixpath.normpath(posixpath.join(folder, each)) for each in named if each]
    return settings, projects


def _settings(raw: dict[str, Any]) -> dict[str, Any]:
    build = table_in(raw, "build-system")
    project = table_in(raw, "project")
    pdm = table_in(raw, "tool", "pdm")
    poetry = table_in(raw, "tool", "poetry")
    result: dict[str, Any] = {
        "build-system": {k: build[k] for k in ("requires", "build-backend") if k in build},
        "project": {k: project[k] for k in PROJECT_SETTINGS if k in project},
        "dependency-groups": table_in(raw, "dependency-groups"),
        "tool": {"pdm": {k: pdm[k] for k in _PDM_SETTINGS if k in pdm}},
    }
    if "project" not in raw and poetry:  # PDM reads these then
        result["tool"]["poetry"] = {k: poetry[k] for k in POETRY_SETTINGS if k in poetry}
    result["tool"] = {name: value for name, value in result["tool"].items() if value}
    return {name: value for name, value in result.items() if value}


def _config(raw: Mapping[str, Any]) -> dict[str, Any]:
    result = {
        name: {k: table[k] for k in keys if k in table and not isinstance(table[k], dict)}
        for name, keys in _CONFIG.items()
        if (table := table_in(raw, name))
    }
    for name, source in table_in(raw, "pypi").items():
        if isinstance(source, dict):
            result["pypi"][name] = {k: source[k] for k in _SOURCE if k in source}
    return result


def _requirements(settings: Mapping[str, Any]) -> list[str]:
    groups = table_in(settings, "tool", "pdm", "dev-dependencies").values()
    lines = [line for each in groups if isinstance(each, list) for line in each]
    overrides = table_in(settings, "tool", "pdm", "resolution", "overrides")
    lines += [f"{k} @ {v}" for k, v in overrides.items() if isinstance(v, str) and ":" in v]
    return [*standard_requirements(settings), *(line for line in lines if isinstance(line, str))]


def _from_git(
    tree: TreeReader, settings: Mapping[str, dict[str, Any]], projects: dict[str, Project]
) -> Iterator[str]:
    for table in settings.values():
        yield from (name for name, each in poetry_dependencies(table) if "git" in each)
        yield from from_git(_requirements(table), {})
    yield from from_git([], projects)
    # What they depend on in turn. One table of the lockfile is one package.
    locked = [tree.read_text(name) or "" for name in (LOCK, PYLOCK)]
    for block in re.split(r"\[\[packages?\]\]", "\n".join(locked))[1:]:
        name = re.search(r'^name = "([\w.-]{1,200})"$', block, re.MULTILINE)
        if name and re.search(r'^(?:git = "|vcs = |\[packages\.vcs\])', block, re.MULTILINE):
            yield name[1]
