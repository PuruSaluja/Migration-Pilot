"""The fetch of uv (SPEC §9.3). Like `pip_fetch.py` this file runs in the fetch container, with the
image's Python (3.9 to 3.13), and not in mpilot: `fetch_uv.py` sends both.

uv downloads everything an install needs, what is needed to build a source package too, and then
starts the build. The kernel refuses that, and uv stops. So

- `uv sync` is repeated without the packages it could not build, until nothing is missing. The
  repository's projects are among them: only their settings are here. (uv builds those that use
  `uv_build` itself, starting nothing, and stops because their code is not here);
- for a new lockfile uv wants to know what a source package depends on, and builds it if it does
  not say so in a way uv trusts. It is told what the package was published with instead
  (`dependency-metadata`). That leaves marks in the lockfile, which are taken out again.
"""

from __future__ import annotations

import json
import os
import pathlib
import re
import sys
import tempfile
from typing import Any

from mpilot.verify.pip_fetch import MAX_BUILDS, published, refuse_programs

PROGRAM = "/usr/local/bin/uv"
LOCK = pathlib.Path("uv.lock")
#: How uv says that it has downloaded all it needs for a build and may not start it.
STOPPED = re.compile(r"Failed to (?:download and )?build `([^`]+)`")
REFUSED = re.compile(r"Failed to run `[^`]+`\n.*Permission denied")
NO_CODE = re.compile(r"Failed to build `([^`]+ @ file:[^`]+)`\n.*Expected a Python module at")
UNREADABLE = re.compile(r"^warning: Failed to parse .* during settings discovery", re.MULTILINE)
LOCAL = r"^source = \{ (?:editable|virtual|directory) = "  # a project of the repository
#: What setuptools, hatchling and pdm-backend ask for only when they are run.
ASKED_FOR_LATER = [["wheel"], ["editables"]]
#: What uv does to requirements and versions that break the rules when it has built a package
#: (`uv-pypi-types`, lenient_requirement.rs), one after the other until they can be read. What it
#: is told has to keep the rules.
MAX_TEXT = 1000  # of one of them: a pattern can take the square of it
MAX_REPAIRS = 1000  # for one package: uv is asked about each
REPAIRS = [
    (r"(\d)([<>=~^!])", r"\1,\2"),
    (r"!=~((?:\d\.)*\d)", r"!=\1.*"),
    (r"(<=|>=|<|>)\s*(\d+(\.\d+)*)\.\*", r"\1\2"),
    (r"(\d\.\d)+\*", r"\1.*"),
    (r",\s*$", ""),
    (r">dev", ">0.0.0dev"),
    (r"(\d+(\.\d)*(a|b|rc|post|dev)\d+)\.0", r"\1"),
    (r"['\"]([*\d])|([*\d])['\"]", r"\1\2"),
]


def say(text: str) -> None:
    print(text, file=sys.stderr, flush=True)  # noqa: T201


def uv(program: int, *args: str, **env: str) -> tuple[int, str]:
    """Runs uv from its open file, the one thing the kernel still allows (`refuse_programs`)."""
    with tempfile.TemporaryFile() as output:
        child = os.fork()
        if child == 0:
            try:
                os.dup2(output.fileno(), 1)
                os.dup2(output.fileno(), 2)
                os.execve(program, ["uv", *args], {**os.environ, **env})  # noqa: S606
            finally:
                os._exit(127)
        code = os.waitstatus_to_exitcode(os.waitpid(child, 0)[1])
        output.seek(0)
        return code, output.read().decode("utf-8", "replace")


def stopped_at(output: str) -> list[str]:
    """The packages whose build was refused: `six==1.0`, `a @ file:///...`. The second one is
    needed to build the first."""
    refused = REFUSED.search(output)
    return STOPPED.findall(output[: refused.start()]) if refused else NO_CODE.findall(output)


def toml(known: dict[str, Any]) -> str:
    # A JSON string is one of TOML too, if it has the characters themselves.
    return "".join(
        f"{key} = {json.dumps(value, ensure_ascii=False)}\n"
        for key, value in known.items()
        if value
    )


def accepts(program: int, known: dict[str, Any]) -> bool:
    """Whether uv can read this. If it cannot, it goes on without any of the settings, and so may
    take other versions, or from another index, than the repository says."""
    with tempfile.TemporaryDirectory() as folder:
        file = pathlib.Path(folder, "pyproject.toml")
        file.write_text(f"[[tool.uv.dependency-metadata]]\n{toml(known)}", "utf-8", "replace")
        code, output = uv(program, "cache", "dir", f"--directory={folder}")
    return code == 0 and not UNREADABLE.search(output)


def repaired(program: int, key: str, text: str) -> str | None:
    """`text` as uv accepts it for `key`, or None."""
    if len(text) > MAX_TEXT:
        return None
    for pattern, by in [("$^", ""), *REPAIRS]:
        text = re.sub(pattern, by, text)
        if accepts(program, {"name": "x", key: text if key == "requires-python" else [text]}):
            return text
    return None


def metadata(program: int, package: str) -> str | None:
    """What a source package that uv has just unpacked was published with, as TOML."""
    name, _, version = package.partition("==")
    cache = pathlib.Path(os.environ["UV_CACHE_DIR"])
    found = [
        source
        for index in ("pypi", "index/*")
        for source in cache.glob(f"sdists-v*/{index}/{name}/{version}/*/src")
    ]
    if not version or not found:
        return None
    headers, requires, extras = published(max(found, key=lambda path: path.stat().st_mtime))
    known = {
        "name": name,
        "version": version,
        "requires-dist": requires,
        "requires-python": headers.get("Requires-Python"),
        "provides-extra": extras,
    }
    if not accepts(program, known):
        if len(requires) + len(extras) > MAX_REPAIRS:
            say(f"[mpilot] {package} has too many requirements that uv cannot read")
            return None
        good = {each: repaired(program, "requires-dist", each) for each in requires}
        for each in (each for each, text in good.items() if text is None):
            say(f"[mpilot] {package} asks for {each[:200]!r}, which uv cannot read")
            return None
        python = known["requires-python"]
        known["requires-dist"] = [*good.values()]
        known["requires-python"] = python and repaired(program, "requires-python", python)
        known["provides-extra"] = [
            each for each in extras if accepts(program, {"name": "x", "provides-extra": [each]})
        ]
    return toml(known)


def lock(program: int, spec: dict[str, Any]) -> int:
    told: dict[str, str] = {}
    while True:
        code, output = uv(program, "lock")
        if told and UNREADABLE.search(output):
            say(f"{output}\n[mpilot] uv cannot read its settings")
            return code or 1
        if code == 0:
            break
        [package, *_] = stopped_at(output) or [""]
        known = (
            metadata(program, package) if package not in told and len(told) < MAX_BUILDS else None
        )
        if known is None:
            say(output)
            return code
        told[package] = known
        with open(spec["config"], "a", encoding="utf-8") as config:
            config.write(f"\n[[{spec['key']}]]\n{known}")
    say(output)
    text = LOCK.read_text("utf-8")
    LOCK.write_text(without_marks(text, {*told}, {*spec["unversioned"]}), "utf-8")
    return 0


def without_marks(text: str, told: set[str], unversioned: set[str]) -> str:
    """The lockfile without what uv was `told`, and without the version we made up for a project
    whose version only its build knows. uv does not write that one either, but for a setup.py we
    could not read the version of: there the install's `uv sync` puts the real one in."""
    kept = []
    for block in text.split("\n\n"):
        name = re.search(r'^name = "([^"]+)"$', block, re.MULTILINE)
        version = re.search(r'^version = "([^"]+)"$', block, re.MULTILINE)
        if name and version and block.startswith("[[manifest.dependency-metadata]]"):
            if f"{name[1]}=={version[1]}" in told:
                continue
        elif name and name[1] in unversioned and re.search(LOCAL, block, re.MULTILINE):
            block = block.replace('\nversion = "9999"\n', "\n", 1)
        kept.append(block)
    return "\n\n".join(kept).rstrip("\n") + "\n"


def download(program: int, spec: dict[str, Any]) -> int:
    left_out: list[str] = []
    notes = []  # shown to the owner if the install fails (`install.py`)
    with tempfile.TemporaryDirectory() as folder:
        while True:
            code, output = uv(
                program,
                *("sync", "--frozen", *spec["options"]),
                *(f"--no-install-package={name}" for name in left_out),
                # A new one each time: uv would have to start the Python of the last one.
                UV_PROJECT_ENVIRONMENT=f"{folder}/{len(left_out)}",
            )
            if code == 0:
                break
            packages = stopped_at(output)
            name = re.split(r"==| @ ", packages[0])[0] if packages else ""
            if not name or name in left_out or len(left_out) >= MAX_BUILDS:
                say(output)
                return code
            left_out.append(name)
            if len(packages) > 1:
                notes.append(f"{name} may not install: to build it, {packages[1]} is built first")
        say(output)
        for n, needs in enumerate([*ASKED_FOR_LATER, *spec["later"]] if left_out else []):
            code, output = uv(
                program, "pip", "install", f"--target={folder}/later{n}", "--", *needs
            )
            if code:
                say(output)
                notes.append(f"not downloaded, a build may need it: {' '.join(needs)}")
    for note in notes:
        say(f"[mpilot] {note}")
    return 0


def main(spec: dict[str, Any]) -> int:
    """`lock`: write a new lockfile first; `options` for `uv sync`; `later`: requirements of builds
    that only their code asks for; `config`, `key`: where uv is told about source packages;
    `unversioned`: the projects whose version we made up."""
    program = os.open(PROGRAM, os.O_RDONLY)
    # uv asks a Python what it is, by running it, and remembers that. This one is the image's.
    with tempfile.TemporaryDirectory() as folder:
        code, output = uv(
            program,
            *("python", "find", os.environ["UV_PYTHON"]),
            *("--no-config", "--no-project", f"--directory={folder}"),
        )
    if code:
        say(output)
        return code
    refuse_programs(by_handle=True)
    return (lock(program, spec) if spec["lock"] else 0) or download(program, spec)
