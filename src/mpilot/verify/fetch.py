"""What a package manager's fetch needs (SPEC §9.3): one `FetchPlan` per manager, made from a
commit of the mirror. `install.py` carries it out; `fetch_node.py` makes the plans for npm,
pnpm and yarn 1, `fetch_yarn.py` those for yarn 2 to 4, `fetch_python.py` those for pip,
`fetch_uv.py` those for uv, `fetch_poetry.py` those for Poetry and `fetch_pdm.py` those for PDM."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from mpilot.models.artifacts import FileBlob
from mpilot.policy.gate import TreeReader

#: Packed packages a manifest can name as `file:x.tgz`.
ARCHIVES: Final = (".tgz", ".tar.gz", ".tar")
MAX_FILE_BYTES: Final = 100 * 1024 * 1024
PYPI_HOSTS: Final = frozenset({"pypi.org", "files.pythonhosted.org"})

#: Runs the last of several `scripts` in a container: `python -c LOADER <scripts> <JSON for main>`.
LOADER: Final = """
import json, sys, types
for name, text in json.loads(sys.argv[1]):
    module = sys.modules[name] = types.ModuleType(name)
    exec(compile(text, name, "exec"), module.__dict__)
sys.exit(module.main(json.loads(sys.argv[2])))
"""


def scripts(*names: str) -> list[tuple[str, str]]:
    """Files of this folder as text, each with its module name: a later one can import from an
    earlier one. mpilot itself never imports them."""
    folder = Path(__file__).parent
    return [
        (f"mpilot.verify.{name}", (folder / f"{name}.py").read_text(encoding="utf-8"))
        for name in names
    ]


def program(*names: str) -> str:
    """The same `scripts` as one Python file, which passes its arguments on to the last one."""
    return (
        "import sys, types\n"
        f"for name, text in {scripts(*names)!r}:\n"
        "    module = sys.modules[name] = types.ModuleType(name)\n"
        '    exec(compile(text, name, "exec"), module.__dict__)\n'
        "sys.exit(module.main())\n"
    )


@dataclass(frozen=True)
class FetchPlan:
    argv: tuple[str, ...]  # runs no code of the repository or of a package
    files: Mapping[str, FileBlob]  # the clean copy
    hosts: frozenset[str]
    take: tuple[str, ...]  # lockfiles the fetch may write, for the workspace
    before: str  # shell code in front of the install command, for the install without network
    from_git: Callable[[], Iterable[str]]  # packages that come straight from a git repository
    notes: tuple[str, ...] = ()  # said when the fetch or the install fails
    always: tuple[str, ...] = ()  # said whatever comes of it


def copy_files(tree: TreeReader, wanted: Callable[[str, str], bool]) -> dict[str, FileBlob]:
    """The regular files of `tree` for which `wanted(path, name)` holds, but nothing from a
    committed `node_modules`: a package manager takes what it finds there for installed, without
    checking it (pnpm its plugins, which the fetch then keeps for other runs)."""
    files = {}
    for path in tree.paths():
        if "node_modules" in path.split("/"):
            continue
        if wanted(path, path.rpartition("/")[2]):
            data = tree.read_bytes(path, MAX_FILE_BYTES)
            if data is not None:
                files[path] = FileBlob(mode="100644", data=data)
    return files


def is_archive(name: str) -> bool:
    return name.lower().endswith(ARCHIVES)


def is_package(name: str) -> bool:
    """A packed Python package."""
    return is_archive(name) or name.lower().endswith((".whl", ".zip"))
