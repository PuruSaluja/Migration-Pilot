"""The fetch of PDM (SPEC §9.3). Like `pip_fetch.py` this file runs in the fetch container and not
in mpilot: `fetch_pdm.py` sends it. The Python is that of PDM (3.9 to 3.13), the version of PDM the
one in the images, 2.26.9.

PDM itself resolves and downloads, but it would run other people's code in these places:

- to learn what a source package depends on, when its pyproject.toml does not say so. Here it gets
  the metadata the package was published with, and only those files are unpacked;
- to build a source package. Here what the build needs is downloaded instead;
- the plugins in the folder of the project, which are not loaded, and the scripts it names for
  before and after a step (`HookManager`).

Nothing is installed either. The kernel refuses to start any other program (`refuse_programs`), so
what is missed here fails and does not run.
"""

from __future__ import annotations

import os
import pathlib
import re
import sys
import tempfile
from collections.abc import Collection
from typing import Any

from mpilot.verify.pdm_offline import ask_through, transport
from mpilot.verify.pip_fetch import (
    ASKED_FOR_LATER,
    published_metadata,
    refuse_programs,
    unpack,
)

PYTHON = "/usr/local/bin/python"
#: What builds need, with what is already fetched or on its way: a tool can need itself.
builds: set[frozenset[str]] = set()
notes: list[str] = []
project_needs: list[list[str]] = []  # what only the code of a project's build asks for


def say(text: str) -> None:
    print(text, file=sys.stderr, flush=True)  # noqa: T201


def pythons() -> dict[str, Any]:
    """The Python of the project and, for plugins, that of PDM. What PDM wants to know of them, it
    learns by running them: so all of it is asked here, and the answers are remembered."""
    from pdm.models.in_process import get_env_spec
    from pdm.models.python import PythonInfo

    known = {}
    for path in (PYTHON, sys.executable):
        info = PythonInfo.from_path(path)
        for name in ("valid", "version", "implementation", "is_32bit", "identifier"):
            getattr(info, name)
        get_env_spec(info.executable.as_posix())  # remembers it itself
        known[path] = known[str(info.path)] = known[str(info.executable)] = info
    return known


def metadata(self: Any, source: pathlib.Path, _parent: str) -> Any:
    """Instead of `PreparedCandidate._get_metadata_from_build`. The install may build it to know,
    also if it does not install it. (A project of the repository has a PKG-INFO of ours.)"""
    from pdm.compat import importlib_metadata

    name = self.candidate.name or source.name
    try:
        needs_of(self.environment, source, name)
    except Exception as error:  # PDM goes on without
        say(str(error))
        notes.append(f"not downloaded: what the build of {name} needs")
    folder = published_metadata(source, name, self.candidate.version or "0")
    expand_paths(source, folder / "METADATA")
    self._metadata_dir = str(folder)
    return importlib_metadata.PathDistribution(folder)


def expand_paths(source: pathlib.Path, file: pathlib.Path) -> None:
    """A project means its own folder with `${PROJECT_ROOT}`, and its build would say which one
    that is. PDM would take that of the root."""
    lines = file.read_text("utf-8").splitlines()
    if not any("PROJECT_ROOT" in line or "{root" in line for line in lines):
        return
    from pdm.compat import tomllib
    from pdm.models.backends import get_backend_by_spec

    settings = tomllib.loads((source / "pyproject.toml").read_text("utf-8"))
    backend = get_backend_by_spec(settings.get("build-system", {}))(source)
    lines = [
        backend.expand_line(line) if line.startswith("Requires-Dist:") else line for line in lines
    ]
    file.write_text("\n".join(lines) + "\n", "utf-8")


def build(self: Any) -> pathlib.Path:
    """Instead of `PreparedCandidate.build`: fetch what the build needs."""
    self._obtain(allow_all=False)
    if self._cached:
        return pathlib.Path(self._cached)
    source = pathlib.Path(self._unpacked_dir)
    needs_of(self.environment, source, self.candidate.name or source.name)
    return source


def install(self: Any, candidate: Any) -> None:
    """Instead of `InstallManager.install`."""
    candidate.prepare(self.environment).build()


def needs_of(environment: Any, source: pathlib.Path, name: str) -> None:
    from pdm.builders.base import EnvBuilder
    from pdm.compat import tomllib

    file = source / "pyproject.toml"
    settings = tomllib.loads(file.read_text("utf-8")) if file.is_file() else {}
    needs = settings.get("build-system", EnvBuilder.DEFAULT_BACKEND)["requires"]
    fetch(environment, needs)
    asked = [
        later
        for need in sorted(needs)
        for backend, later in ASKED_FOR_LATER.items()
        if re.match(rf"{backend}\b", need.strip(), re.IGNORECASE)
    ]
    for later in [*asked, *project_needs]:
        try:
            fetch(environment, later)
        except Exception as error:  # the build may do without
            say(str(error))
            notes.append(f"not downloaded, the build of {name} may need it: {' '.join(later)}")


def fetch(environment: Any, needs: Collection[str]) -> None:
    """Resolved the way PDM does it for a build: by itself, for an environment of its own."""
    from pdm.environments import PythonEnvironment
    from pdm.installers.core import install_requirements
    from pdm.models.requirements import parse_requirement

    if not needs or frozenset(needs) in builds:
        return
    builds.add(frozenset(needs))
    python = str(environment.interpreter.path)
    try:
        empty = PythonEnvironment(environment.project, python=python, prefix=tempfile.mkdtemp())
        requirements = [parse_requirement(need) for need in needs]
        for requirement in requirements:
            requirement.groups = ["default"]
        install_requirements(requirements, empty, allow_uv=False)
    except BaseException:
        builds.discard(frozenset(needs))  # PDM tries again what failed
        raise


def replace_what_runs_code(known: dict[str, Any]) -> None:
    from pdm.cli.hooks import HookManager
    from pdm.core import Core
    from pdm.environments import PythonEnvironment, python
    from pdm.installers.manager import InstallManager
    from pdm.models.candidates import PreparedCandidate
    from pdm.models.python import PythonInfo
    from pdm.project import Project
    from unearth import preparer

    nothing = tempfile.mkdtemp()
    names = ("purelib", "platlib", "scripts", "data", "include", "stdlib", "platstdlib")
    changes: list[tuple[Any, str, Any]] = [
        (Core, "load_plugins", lambda _: None),
        (HookManager, "try_emit", lambda *_, **__: None),
        (PreparedCandidate, "_get_metadata_from_build", metadata),
        (PreparedCandidate, "build", build),
        (InstallManager, "install", install),
        (preparer, "unpack_archive", lambda file, to, reporter=None: unpack(str(file), str(to))),
        (Project, "resolve_interpreter", lambda _: known[PYTHON]),
        (Project, "get_environment", lambda self: PythonEnvironment(self)),
        (PythonInfo, "from_path", lambda path: known[str(path)]),
        # Every environment is an empty one.
        (python, "get_sys_config_paths", lambda *_, **__: dict.fromkeys(names, nothing)),
    ]
    for where, name, new in changes:
        getattr(where, name)  # a PDM that calls it something else must not go on
        setattr(where, name, new)
    # Around PDM's own cache, so that what comes from there is kept for this install too.
    ask_through(transport)


def pdm(*args: str) -> int:
    from pdm.core import Core
    from pdm.models.candidates import PreparedCandidate

    PreparedCandidate._build_dir_cache.clear()  # folders the last one has deleted
    core = Core()
    try:
        with core.exit_stack:
            core.main([*args])
    except SystemExit as end:
        return end.code if isinstance(end.code, int) else int(end.code is not None)
    return 0


def main(spec: dict[str, Any]) -> int:
    """`answers`: the name for the answers of the index; `steps`: the arguments for each `pdm`;
    `later`: requirements of builds that only the code of the repository's projects asks for."""
    cache = pathlib.Path(os.environ["MPILOT_CACHE"])
    (cache / "http").mkdir(parents=True, exist_ok=True)
    # Of what PDM remembers, only the files are for the next fetch too: from the rest it would know
    # without asking, and the install could not.
    fresh = tempfile.mkdtemp()
    os.symlink(cache / "http", pathlib.Path(fresh, "http"))
    os.environ["PDM_CACHE_DIR"] = fresh
    os.environ["MPILOT_ANSWERS"] = spec["answers"]
    known = pythons()
    refuse_programs()
    replace_what_runs_code(known)
    project_needs.extend(spec["later"])
    code = 0
    for step in spec["steps"]:
        code = code or pdm(*step)
    for note in dict.fromkeys(notes):
        say(f"[mpilot] {note}")
    return code
