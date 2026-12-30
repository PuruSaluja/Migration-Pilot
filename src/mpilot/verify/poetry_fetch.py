"""The fetch of Poetry (SPEC §9.3). Like `pip_fetch.py` this file runs in the fetch container and
not in mpilot: `fetch_poetry.py` sends it. The Python is that of Poetry (3.9 to 3.13), the version
of Poetry the one in the images, 2.2.1.

Poetry itself resolves and downloads, but it would run other people's code in three places:

- to learn what a source package depends on, when its metadata does not say so. Here it gets the
  metadata the package was published with, and only those files are unpacked: Poetry would also
  take over the settings in a `poetry.toml` of the package;
- to build a source package. Here what the build needs is downloaded instead;
- the plugins the project asks for. They are downloaded and not loaded.

Nothing is installed either. The kernel refuses to start any other program (`refuse_programs`), so
what is missed here fails and does not run.
"""

from __future__ import annotations

import copy
import functools
import os
import pathlib
import re
import sys
import tempfile
import urllib.parse
from collections.abc import Collection
from typing import Any

from mpilot.verify.pip_fetch import ASKED_FOR_LATER, published, refuse_programs, unpack
from mpilot.verify.poetry_offline import keep, question

PYTHON = "/usr/local/bin/python"
#: What builds need, with what is already fetched or on its way: a tool can need itself.
builds: set[frozenset[str]] = set()
notes: list[str] = []
project_needs: list[list[str]] = []  # what only the code of a project's build asks for


def say(text: str) -> None:
    print(text, file=sys.stderr, flush=True)  # noqa: T201


def environment() -> Any:
    """An empty virtual environment of the image's Python. What Poetry wants to know of it, it
    learns by running that Python: so all of it is asked here, and the answers are remembered."""
    from poetry.utils.env import EnvManager, VirtualEnv

    folder = pathlib.Path(tempfile.mkdtemp(), "venv")
    EnvManager.build_venv(folder, executable=pathlib.Path(PYTHON))
    env = VirtualEnv(folder)
    env.run_python_script = functools.lru_cache(maxsize=None)(env.run_python_script)
    for name in ("version_info", "marker_env", "supported_tags", "sys_path", "paths"):
        getattr(env, name)
    for name in ("site_packages", "purelib", "platlib", "usersite", "userbase"):
        getattr(env, name)
    env.includes_system_site_packages  # noqa: B018
    return env


def remembering(request: Any) -> Any:
    """`Authenticator.request`, which also keeps the answers of the index for the install."""

    def asked(
        self: Any, method: str, url: str, raise_for_status: bool = True, **options: Any
    ) -> Any:
        response = request(self, method, url, raise_for_status=False, **options)
        headers = options.get("headers") or {}
        whole = method.lower() == "get" and not options.get("stream") and "Range" not in headers
        if whole and response.status_code < 500:
            keep(question(url, headers), response)
        if raise_for_status:
            response.raise_for_status()
        return response

    return asked


def info(cls: Any, path: pathlib.Path) -> Any:
    """Instead of `PackageInfo.from_directory`, which builds what does not say what it needs. `path`
    is an unpacked source package, or a project of the repository with a PKG-INFO of ours."""
    project = None
    if pathlib.Path.cwd() in (path.resolve(), *path.resolve().parents):
        project = cls._get_poetry_package(path)
    if project:
        found = cls.from_package(project)
    else:
        headers, requires, _ = published(path)
        found = cls(
            name=headers.get("Name"),
            version=headers.get("Version"),
            summary=headers.get("Summary"),
            requires_dist=requires,
            requires_python=headers.get("Requires-Python"),
        )
    found._source_type = "directory"
    found._source_url = path.as_posix()
    return found


def unpack_metadata(source: pathlib.Path, dest: pathlib.Path, zip: bool) -> None:
    """Instead of `extractall`. One folder, as in a source package."""
    unpack(str(source), str(dest / "source"))


def prepare(self: Any, archive: pathlib.Path, *_args: Any, **_options: Any) -> pathlib.Path:
    """Instead of `Chef.prepare`, which builds a wheel: fetch what the build needs. The result is
    not used, but Poetry removes that of a folder afterwards."""
    if archive.suffix == ".whl":
        return archive
    if archive.is_dir():
        needs_of(self._env, self._pool, archive, archive.name)
        return pathlib.Path(tempfile.mkstemp()[1])
    with tempfile.TemporaryDirectory() as folder:
        unpack(str(archive), folder)
        needs_of(self._env, self._pool, pathlib.Path(folder), archive.name)
    return archive


def needs_of(env: Any, pool: Any, source: pathlib.Path, name: str) -> None:
    from build import ProjectBuilder

    needs = ProjectBuilder(source, python_executable=PYTHON).build_system_requires
    fetch(env, pool, needs)
    asked = [
        later
        for need in sorted(needs)
        for backend, later in ASKED_FOR_LATER.items()
        if re.match(rf"{backend}\b", need.strip(), re.IGNORECASE)
    ]
    for later in [*asked, *project_needs]:
        try:
            fetch(env, pool, {*needs, *later})
        except Exception as error:  # the build may do without
            say(str(error))
            notes.append(f"not downloaded, the build of {name} may need it: {' '.join(later)}")


def fetch(env: Any, pool: Any, needs: Collection[str]) -> None:
    """Resolved the way Poetry does it for a build: by itself, in an environment of its own. That
    is empty, also if `env` is that of Poetry, where plugins go."""
    from poetry.utils.isolated_build import IsolatedEnv

    if frozenset(needs) in builds:
        return
    builds.add(frozenset(needs))
    env = copy.copy(env)
    with tempfile.TemporaryDirectory() as folder:
        env._path = pathlib.Path(folder)  # for its lockfile
        env.__class__ = type("Empty", (type(env),), {"sys_path": []})
        IsolatedEnv(env, pool).install(needs)


def needs_of_script(env: Any, folder: str) -> None:
    """Poetry installs its own projects by hand, unless they have a build script: that one is run
    where the build requirements are."""
    from poetry.factory import Factory

    try:
        project = Factory().create_poetry(pathlib.Path.cwd() / folder)
        fetch(env, project.pool, project.pyproject.build_system.requires)
    except Exception as error:  # the command may say `--no-root`
        say(str(error))
        notes.append(f"not downloaded: what the build script of {folder or 'the project'} needs")


def needs_of_projects(env: Any) -> None:
    """The install makes the lockfile again, and for that Poetry builds every project of the
    repository that is not its own (they have a PKG-INFO of ours), installed or not."""
    from poetry.factory import Factory

    pool = Factory().create_poetry(pathlib.Path.cwd()).pool
    for info in sorted(pathlib.Path.cwd().rglob("PKG-INFO")):
        name = info.parent.relative_to(pathlib.Path.cwd()).as_posix()
        try:
            needs_of(env, pool, info.parent, name)
        except Exception as error:  # Poetry may know enough without
            say(str(error))
            notes.append(f"not downloaded: what the build of {name} needs")


def file_name(link: Any) -> str:
    """Instead of `Link.filename`, which can be a path: `%2F` in an address."""
    parts = urllib.parse.urlsplit(link.url)
    return urllib.parse.unquote(parts.path).rstrip("/").rpartition("/")[2] or parts.netloc


def replace_what_runs_code(env: Any) -> None:
    from poetry.core.packages.utils.link import Link
    from poetry.inspection import info as inspection
    from poetry.installation.chef import Chef
    from poetry.installation.wheel_installer import WheelInstaller
    from poetry.plugins.plugin_manager import PluginManager
    from poetry.utils.authenticator import Authenticator
    from poetry.utils.env import EnvManager

    changes: list[tuple[Any, str, Any]] = [
        (inspection.PackageInfo, "from_directory", classmethod(info)),
        (inspection, "extractall", unpack_metadata),
        (Chef, "prepare", prepare),
        (WheelInstaller, "install", lambda *_: None),
        (PluginManager, "add_project_plugin_path", lambda *_: None),
        (PluginManager, "load_plugins", lambda *_: None),
        (EnvManager, "create_venv", lambda *_, **__: env),
        (Authenticator, "request", remembering(Authenticator.request)),
        (Link, "filename", property(file_name)),
    ]
    for where, name, new in changes:
        getattr(where, name)  # a Poetry that calls it something else must not go on
        setattr(where, name, new)


def poetry(*args: str) -> int:
    from cleo.io.inputs.argv_input import ArgvInput
    from poetry.console.application import Application

    application = Application()
    application.auto_exits(False)
    return int(application.run(ArgvInput(["poetry", *args, "--no-interaction", "--no-ansi"])))


def main(spec: dict[str, Any]) -> int:
    """`lock`: write a new lockfile first (`regenerate`: from nothing); `answers`: the name for
    the answers of the index; `options` for `poetry install`; `later`: requirements of builds that
    only the code of the repository's projects asks for; `scripts`: the folders of Poetry's own
    projects that have a build script."""
    # The install copies it, and Poetry makes none if there is nothing to fetch.
    pathlib.Path(os.environ["POETRY_CACHE_DIR"]).mkdir(parents=True, exist_ok=True)
    os.environ["MPILOT_ANSWERS"] = spec["answers"]
    env = environment()
    refuse_programs()
    replace_what_runs_code(env)
    project_needs.extend(spec["later"])
    again = ["--regenerate"] if spec["regenerate"] else []
    code = (poetry("lock", *again) if spec["lock"] else 0) or poetry(
        "install", "--no-root", *spec["options"]
    )
    if spec["lock"] and not code:
        needs_of_projects(env)
    for folder in [] if code else spec["scripts"]:
        needs_of_script(env, folder)
    for note in dict.fromkeys(notes):
        say(f"[mpilot] {note}")
    return code
